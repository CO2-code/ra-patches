# Westwood RA1 native recording and playback

This repairs recording/playback in the Westwood 3.03 binary shipped by the client
package. Native C handles the replay container inside the patched game; assembly
connects it to the original queue, header and file functions. The client launches
`ra95.dat` directly, using its existing replay UI and settings unchanged.

## Build

Requires Python 3, NASM, 32-bit-capable GCC and GNU ld with i386pe support on PATH.
The additive builder accepts only the pristine package binary from base commit
`cab197416e7d4934d548419496d99918a7a3886a`, SHA-256
`3d9eef850b9d59191330d3dc4a60ca1a1741663d62bf4c817f1203db813af60e`.

```powershell
python tools/replay/build_test_binary.py original.dat out/ra95.dat
python tools/replay/build_test_binary.py original.dat out/ra95-trace.dat --trace
```

Input is never overwritten. The builder assembles the same replay code used by
the Makefile, compiles the native C provider/miniz, links with no runtime imports,
and adds separate RX code/constants and RW data sections. It writes a hash and
patch audit manifest. Package-spawner adapter addresses are valid only for this
hash. `--trace` additionally writes development trace files; native state checks
are included in both builds.

Full Makefile builds include the same native modules and corresponding spawner
changes. Modules assemble/compile locally, but a complete legacy default build
has not been validated. Runtime evidence belongs to the additive package build.
The miniz amalgamation/license is vendored from the YR spawner's existing copy.
SHA-256 uses this repository's public-domain implementation with private symbols.

## Engine repairs

`src/replay.asm` restores seed serialization, replaces the spawner player list
before loading the header, reseeds after load, and repairs skirmish frame-zero and
house execution. Multiplayer preserves the CRC's synchronized RNG cadence,
consumes FRAMEINFO without offline transport comparisons, and handles remote EXIT
through the live patched departure handler. A player who lost connection has no EXIT
event, so the recorder adds a marked one (see NATIVE-FORMAT.md). Queue writes, counts and events are
checked. The recorded player's sidebar remains visible; cameo clicks are ignored
before factory/placement changes. Viewer commands never enter the simulation, so
`Queue_Options` and `Queue_Exit` are redirected in playback: Options (button, Escape)
opens the modal dialog directly and Abort Mission ends the viewer.

`src/replay-native.c` records setup before spawner scrubbing, streams compression,
validates playback and compares frame/RNG/CRC samples. Version-3 recordings also
store accepted incoming chat and the local player's displayed messages with their
frame, sender and color; playback restores those messages without network traffic.
Recording writes are also copied to `native-replay-recovery.journal`. The journal
stores raw event, check and chat records and flushes a recovery checkpoint after
the first complete frame and then every 300 frames. On the next game startup, an
interrupted recording is rebuilt from the last durable checkpoint; at most the
frames since that checkpoint are lost.
Successful finalization removes the journal. Recovery requires the exact recording
executable; an unrecoverable journal or one from another build is preserved and
reported rather than overwritten. Version-2 recordings remain readable.
`replay-native-hooks.asm` bridges Watcom
register calls to cdecl, redirects only the recording object, and runs the world-state
exporter during playback, including while seeking.
`src/spawn.asm` binds the provider, defers header saving until options are loaded,
aborts invalid playback, and skips live networking. `shipped-spawner.asm` adapts
the already-linked package spawner to the same behavior.

`replay-controls.c` and `replay-controls-hooks.asm` provide the in-game playback
bar, pause/resume, speed adjustment, frame stepping and seeking. Replay keyframes
are stored under `Replays/Keyframes`, moved into a free `SAVEGAME.900+` slot only
while restoring, and removed on viewer close or the next game startup. Existing
user save slots are checked before use; cleanup deletes only files carrying the
replay-keyframe description marker. `spectators-func.c` draws live player-stat cards with destroyed-building totals,
separate vehicle/infantry/vessel/aircraft counts, and standing/destroyed building counts. The Oil Pump gameplay patch is opt-in through `[Settings] EnableOilPumps=Yes` in
`spawn.ini`. The original setting is stored in the replay and restored for playback,
so both sides use the same rules. When enabled, Oil Pumps pay income and give a
one-time capture bonus; the patch respects the map's existing `Capturable` rule and
does not force campaign or map structures to become capturable.

A map that opts in should set the following. `BaseNormal=no` stops a captured
pump from giving its owner building room next to it:

```ini
[V19]
Capturable=yes
BaseNormal=no
```

The patch does not force this. In EA's released source, every proximity test in
`DisplayClass::Passes_Proximity_Check` requires the neighbouring building to have
`IsBase`, which `BuildingTypeClass::Read_INI` loads from `BaseNormal` (default
yes). This has not yet been confirmed in game. A pump does not block placement
that is allowed by another nearby base building.

Forcing it without the map setting would need the RA95 offset of `IsBase`.
Declaration order in `CODE/TYPE.H` suggests bit `0x01` of the byte at `+0x192`
(it matches the known `IsCaptureable` and `IsUnsellable` bits), but that has not
been checked against the binary, so no hook uses it. The optional
world-state JSONL exporter is enabled with `[Settings] EnableWorldStateExport=Yes`;
it is off by default and truncates snapshots after a rewind.

`worldstate-export.c` writes periodic JSONL snapshots during replay playback for
offline inspection. See [WORLDSTATE-EXPORT.md](WORLDSTATE-EXPORT.md),
[CLIENT-INTEGRATION.md](CLIENT-INTEGRATION.md) and [NATIVE-FORMAT.md](NATIVE-FORMAT.md).
There is no external replay launcher or client-source dependency.

## Checks

```powershell
python -m pip install unicorn
python tools/replay/test_native_replay.py
python tools/replay/test_hooks.py out/ra95-trace.dat
python tools/replay/native_smoke_test.py --game-dir C:/Games/RedAlert --binary out/ra95-trace.dat --out out/native-smoke
python tools/replay/native_replay.py "out/native-smoke/Replays/native smoke.repcheck"
```

Use PowerShell quoting around the replay path with spaces. The real-game smoke
test creates one isolated developer installation, records MCV deployment and a
speed event, plays through the native provider, compares every state sample and
the independent diagnostic traces, checks recording off, and exercises malformed
files and an intentionally divergent but correctly hashed state sample. It uses
only its own manifest-verified child processes. Its temporary developer install
is separate from production, which runs directly in the client game directory.

Twenty-eight emitted-x86 tests cover queue/RNG/header/sidebar, offline startup, lost
connections, viewer keys and the end of a match. They check that the chat hooks keep the
message buffers, not that chat is stored. Four format tests cover version-2 compatibility and version-3 chat validation. The raw-stream
development tools (`replay_test.py`, `smoke_test.py`, `--legacy-raw`) remain useful
for individual queue regressions; they are not installed or used by the client.

The native provider also reproduced all 11,522 frame/RNG/CRC samples from the
longer local human recording. Fresh native recording/playback reproduces its
samples as well. Earlier raw-queue regressions include two-peer protocol 2/rate 3
and protocol 0/rate 5 games. Broad real-network, custom-map, defeat, alliance and
special-weapon coverage remains review work. Campaigns and resumed saves are outside this initial port. The new replay controls
are RA1-native and do not depend on the YR viewer widgets.
