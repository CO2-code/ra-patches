"""Build an additive replay test patch against one verified package executable.

Uses the same src/replay.asm as a normal ra-patches build, plus the package's
spawner adapter. Never patches the input in place. Python and GNU binutils/NASM
are required; the obsolete full ra-patches build environment is not required.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

SHIPPED_SHA256 = "3d9eef850b9d59191330d3dc4a60ca1a1741663d62bf4c817f1203db813af60e"
ROOT = Path(__file__).resolve().parents[2]


def load_manifest_expected_bytes():
    """Load expected original bytes from the address manifest.

    Returns a dict mapping virtual address -> expected bytes (only for hooks
    whose expected_bytes are known in the manifest).
    """
    manifest_path = ROOT / "tools" / "replay" / "addresses.json"
    if not manifest_path.is_file():
        return {}
    with open(manifest_path) as f:
        manifest = json.load(f)
    result = {}
    for hook in manifest.get("hooks", []):
        expected = hook.get("expected_bytes")
        if expected is not None:
            result[hook["address_int"]] = bytes.fromhex(expected)
    return result


def load_manifest_addresses():
    """Load the set of all hook addresses recorded in the address manifest.

    Returns a set of virtual address integers. The additive builder compiles
    only a subset of the repository's ASM files, so not every manifest entry
    will appear in a given build; conversely, every emitted patch descriptor
    must have a corresponding manifest entry.
    """
    manifest_path = ROOT / "tools" / "replay" / "addresses.json"
    if not manifest_path.is_file():
        return set()
    with open(manifest_path) as f:
        manifest = json.load(f)
    return {hook["address_int"] for hook in manifest.get("hooks", [])}


def align(value, alignment):
    return (value + alignment - 1) // alignment * alignment


class PE:
    def __init__(self, data):
        self.data = bytearray(data)
        self.pe = struct.unpack_from("<I", data, 0x3C)[0]
        if data[self.pe:self.pe + 4] != b"PE\0\0":
            raise ValueError("Not a PE executable")
        self.coff = self.pe + 4
        self.count = struct.unpack_from("<H", data, self.coff + 2)[0]
        self.opt = self.coff + 20
        if struct.unpack_from("<H", data, self.opt)[0] != 0x10B:
            raise ValueError("Expected PE32")
        self.base = self.u32(self.opt + 28)
        self.section_alignment = self.u32(self.opt + 32)
        self.file_alignment = self.u32(self.opt + 36)
        self.image_size = self.u32(self.opt + 56)
        self.table = self.opt + struct.unpack_from("<H", data, self.coff + 16)[0]
        self.sections = []
        for i in range(self.count):
            offset = self.table + 40 * i
            name, size, rva, raw_size, raw = struct.unpack_from("<8sIIII", data, offset)
            self.sections.append((name.rstrip(b"\0"), size, rva, raw_size, raw))

    def u32(self, offset):
        return struct.unpack_from("<I", self.data, offset)[0]

    def offset(self, address, length=1):
        rva = address - self.base
        for _, _, start, raw_size, raw in self.sections:
            if start <= rva and rva + length <= start + raw_size and raw:
                return raw + rva - start
        raise ValueError(f"Patch has no file-backed section: {address:#x}+{length}")

    def section_data(self, name):
        for n, size, _, raw_size, raw in self.sections:
            if n == name:
                return bytes(self.data[raw:raw + min(size, raw_size)])
        raise ValueError(f"Missing section {name!r}")

    def append_section(self, name, code, flags):
        header = self.table + 40 * self.count
        if header + 40 > self.u32(self.opt + 60):
            raise ValueError("No room for another section header")
        if any(self.data[header:header + 40]):
            raise ValueError("New section header would overwrite existing data")
        rva = align(self.image_size, self.section_alignment)
        raw = align(len(self.data), self.file_alignment)
        raw_size = align(len(code), self.file_alignment)
        self.data.extend(bytes(raw - len(self.data)))
        self.data.extend(code + bytes(raw_size - len(code)))
        struct.pack_into("<8sIIIIIIHHI", self.data, header,
                         name, len(code), rva, raw_size, raw, 0, 0, 0, 0, flags)
        struct.pack_into("<H", self.data, self.coff + 2, self.count + 1)
        struct.pack_into("<I", self.data, self.opt + 4, self.u32(self.opt + 4) + raw_size)
        struct.pack_into("<I", self.data, self.opt + 56,
                         align(rva + len(code), self.section_alignment))
        struct.pack_into("<I", self.data, self.opt + 64, 0)  # checksum
        self.count += 1
        self.image_size = align(rva + len(code), self.section_alignment)
        return self.base + rva

    def append_code(self, code, writable=False):
        return self.append_section(b".replay", code, 0xE0000020 if writable else 0x60000020)


def build(source, output, trace=False, native=True):
    source, output = Path(source).resolve(), Path(output).resolve()
    if source == output:
        raise ValueError("Input and output must be different files")
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHIPPED_SHA256:
        raise ValueError("Unrecognized input executable; refusing to apply fixed-address hooks")
    image = PE(data)
    payload_base = image.base + align(image.image_size, image.section_alignment)
    for tool in (("nasm", "ld", "gcc") if native else ("nasm", "ld")):
        if not shutil.which(tool):
            raise ValueError(f"Required build tool is not on PATH: {tool}")
    with tempfile.TemporaryDirectory(prefix="ra-replay-") as temporary:
        work = Path(temporary)
        objects = []
        sources = [("replay", ROOT / "src/replay.asm"),
                   ("spawner", ROOT / "tools/replay/shipped-spawner.asm"),
                   ("replay-sidebar", ROOT / "src/replay_sidebar.asm"),
                   ("replay-spectator", ROOT / "tools/replay/replay-spectator.asm")]
        if native:
            sources.extend([("chat", ROOT / "src/chat.asm"),
                            ("chat-self", ROOT / "src/ingame_display_messages_from_yourself.asm"),
                            ("chat-test-stubs", ROOT / "tools/replay/chat-test-stubs.asm")])
            sources.append(("native-hooks", ROOT / "src/replay-native-hooks.asm"))
            sources.append(("controls-hooks", ROOT / "src/replay-controls-hooks.asm"))
            # Oil Pump income + Engineer capture change game state, so a replay recorded with
            # them only stays in sync if the replay build applies them too.
            sources.append(("oil-pump", ROOT / "src/oil_pump.asm"))
        if trace:
            sources.append(("trace", ROOT / "tools/replay/trace.asm"))
        for name, asm in sources:
            obj = work / f"{name}.o"
            defines = (["-DREPLAY_NATIVE"] if native else []) + (["-DREPLAY_TRACE"] if trace else [])
            subprocess.run(["nasm", "-f", "elf", *defines, "-I", str(ROOT / "inc") + "/",
                            "-o", str(obj), str(asm)], check=True)
            objects.append(str(obj))
        if native:
            for name, c in [("native", ROOT / "src/replay-native.c"),
                            ("miniz", ROOT / "src/vendor/miniz/miniz.c"),
                            ("worldstate-export", ROOT / "src/worldstate-export.c"),
                            ("controls", ROOT / "src/replay-controls.c"),
                            # Replaces the shipped exe's old spectator stats panel (see replay-spectator.asm)
                            ("spectators", ROOT / "src/spectators-func.c"),
                            ("oil-pump-func", ROOT / "src/oil_pump-func.c")]:
                obj = work / f"{name}.o"
                subprocess.run(["gcc", "-m32", "-Os", "-std=gnu99", "-ffreestanding", "-fno-builtin", "-fno-strict-aliasing",
                                "-fno-stack-protector", "-fno-asynchronous-unwind-tables",
                                "-mno-stack-arg-probe", "-mno-sse", "-mno-sse2", "-DNDEBUG",
                                "-DMINIZ_NO_STDIO", "-DMINIZ_NO_ARCHIVE_APIS", "-DMINIZ_NO_ZLIB_APIS",
                                "-DMINIZ_NO_MALLOC", "-Dmemcpy=nr_memcpy", "-Dmemset=nr_memset",
                                "-Dmemmove=nr_memmove", "-Dmemcmp=nr_memcmp", "-Dstrlen=nr_strlen",
                                "-include", str(ROOT / "src/replay-native.h"),
                                "-I", str(ROOT / "inc"), "-c", str(c), "-o", str(obj)], check=True)
                objects.append(str(obj))
        script = work / "test.lds"
        script.write_text(f"""SECTIONS {{
          .replay {payload_base:#x} : {{ *(.text*) *(.rdata*) *(.rodata*) }}
          .rstate ALIGN(0x1000) : {{ *(.data*) *(.bss*) *(COMMON) BYTE(0) }}
          .patch ALIGN(0x1000) : SUBALIGN(1) {{ *(.patch*) }}
          /DISCARD/ : {{ *(.drectve) }}
        }}
        _recording_mode = 0x680151;
        _recording_file = 0x6800f1;
        """, encoding="ascii")
        linked = work / "linked.exe"
        subprocess.run(["ld", "-m", "i386pe", "--image-base=0x400000",
                        "--entry=_Replay_Load_Header",
                        "-T", str(script), "-o", str(linked), *objects], check=True)
        linked_image = PE(linked.read_bytes())
        payload = linked_image.section_data(b".replay")
        patches = linked_image.section_data(b".patch")
        writable = linked_image.section_data(b".rstate")
        writable_address = next(linked_image.base + s[2] for s in linked_image.sections if s[0] == b".rstate")
    # Load expected original bytes from the address manifest for all hooks
    # that have them recorded. OIL_PUMP_RETAIL_BYTES is kept as the primary
    # source for those five hooks and is also reflected in the manifest.
    manifest_expected = load_manifest_expected_bytes()

    # Save original bytes at manifest addresses before patching
    # so we can compare against immutable input, not modified image data.
    manifest_addresses = load_manifest_addresses()
    original_bytes = {}
    for addr in manifest_addresses:
        try:
            orig_len = None
            # Find the patch length for this address from the manifest
            for hook in manifest.get("hooks", []):
                if hook["address_int"] == addr:
                    orig_len = hook.get("length")
                    break
            if orig_len is not None:
                orig_bytes = bytes(image.data[image.offset(addr, orig_len):image.offset(addr, orig_len) + orig_len])
                original_bytes[addr] = orig_bytes
        except ValueError:
            pass

    audit = []
    used = set()
    cursor = 0
    while cursor < len(patches):
        if len(patches) - cursor < 8:
            raise ValueError("Truncated patch descriptor")
        address, length = struct.unpack_from("<II", patches, cursor)
        cursor += 8
        if address == 0 and length == 0 and not any(patches[cursor:]):
            break  # PE linker section-end padding
        if length == 0:
            continue  # hack(start, start + 5) emits an empty @CLEAR record
        if cursor + length > len(patches):
            raise ValueError(f"Invalid patch descriptor at {cursor - 8:#x}: "
                             f"{address:#x}, {length}; section length {len(patches)}")
        # Reject patch descriptors whose address has no corresponding entry
        # in the address manifest. The additive builder only compiles a subset
        # of the repository's ASM files, but every emitted descriptor must have
        # a manifest entry so we can validate original bytes.
        manifest_addresses = load_manifest_addresses()
        if address not in manifest_addresses:
            raise ValueError(
                f"Patch descriptor at {address:#x} has no manifest entry; "
                f"add build_test_binary.py's --check-manifest to validate "
                f"manifest completeness, or add the address to addresses.json"
            )
        replacement = patches[cursor:cursor + length]
        cursor += length
        span = set(range(address, address + length))
        if span & used:
            raise ValueError(f"Overlapping patches at {address:#x}")
        used.update(span)
        offset = image.offset(address, length)
        # Use saved original bytes if available, otherwise read from image.data
        if address in original_bytes:
            before = original_bytes[address]
        else:
            before = bytes(image.data[offset:offset + length])
        # Validate original bytes against the manifest (covers hooks whose
        # expected bytes have been recorded). Compare the FULL expected
        # signature, not just the patch overwrite length. The signature may be
        # longer than the patch length (e.g. a multi-byte instruction where only
        # the first few bytes are overwritten).
        expected = manifest_expected.get(address)
        if expected is not None:
            sig_len = len(expected)
            try:
                sig_offset = image.offset(address, sig_len)
            except ValueError:
                raise ValueError(
                    f"Unexpected bytes at {address:#x} (manifest hook): "
                    f"expected signature ({sig_len} bytes) extends beyond section"
                )
            before_sig = bytes(image.data[sig_offset:sig_offset + sig_len])
            if before_sig != expected:
                raise ValueError(
                    f"Unexpected bytes at {address:#x} (manifest hook): "
                    f"expected {expected.hex()}, got {before_sig.hex()}"
                )
        image.data[offset:offset + length] = replacement
        audit.append(dict(address=hex(address), before=before.hex(), after=replacement.hex()))
    if image.append_code(payload) != payload_base:
        raise ValueError("Payload location changed")
    if image.append_section(b".rstate", writable, 0xC0000040) != writable_address:
        raise ValueError("Writable state location changed")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(image.data)
    manifest = dict(input_sha256=SHIPPED_SHA256,
                    output_sha256=hashlib.sha256(image.data).hexdigest(),
                    payload_address=hex(payload_base), payload_size=len(payload), trace=trace,
                    native_container=native, state_address=hex(writable_address), patches=audit)
    output.with_suffix(output.suffix + ".json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Built {output}: {len(audit)} patches, {len(payload)} bytes of replay code")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--trace", action="store_true", help="write per-frame determinism diagnostic traces")
    parser.add_argument("--legacy-raw", action="store_true", help="build only the original raw-stream development hooks")
    args = parser.parse_args()
    build(args.input, args.output, trace=args.trace, native=not args.legacy_raw)
