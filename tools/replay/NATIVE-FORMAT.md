# RA1N versions 2 and 3

All integers are little endian. Version 2 uses HeaderSize 1312 and remains readable. New recordings use version 3 with HeaderSize 1360. The first 1096 bytes retain
the replay-enabled client's YRRP version-1 metadata layout. YR-only RNG/object and
checkpoint/stat fields are zero. Initial speed is mapped to the client's nominal
FPS index; completion is bit 0 at 1056, last frame is at 1052.

| Offset | Field |
| --- | --- |
| 1096 | `RA1N` magic (uint32 0x4e314152) |
| 1100 | Container version 2 (legacy) or 3 (chat stream) |
| 1104 | Native event ABI 1 (Westwood 3.03 with restored Seed) |
| 1108 / 1112 | Raw game spawn.ini offset / byte length |
| 1116 / 1120 / 1124 | Event stream offset / compressed length / raw length |
| 1128 / 1132 / 1136 | Check stream offset / compressed length / raw length |
| 1140 | Reserved, zero |
| 1144 | SHA-256 of uncompressed native event stream (32 bytes) |
| 1176 | SHA-256 of uncompressed check stream (32 bytes) |
| 1208 | SHA-256 of the recording executable (32 bytes) |
| 1240 | SHA-256 of raw game spawn.ini (32 bytes) |
| 1272 | SHA-256 of original map bytes (32 bytes) |
| 1304 / 1308 / 1312 | Version 3 chat stream offset / compressed length / raw length |
| 1316 | Version 3 SHA-256 of uncompressed chat stream (32 bytes) |
| 1348 | Version 3 reserved, twelve zero bytes |

Payloads are contiguous, in this order:

1. Raw-deflate UTF-8 frontend spawn.ini; stored/raw sizes at 1032/1084.
2. Raw-deflate UTF-8 frontend map; stored/raw sizes at 1036/1088.
3. Original game spawn.ini bytes, without a terminator.
4. Raw-deflate native replay header and event blocks.
5. Raw-deflate frame/RNG/CRC samples, each three uint32 values.
6. Version 3 only: raw-deflate chat records. Each record is `frame:uint32`, `color:uint8`, `nickname_length:uint8`, `text_length:uint16`, followed by nickname bytes and message bytes. Records are frame-ordered; nickname and message lengths are bounded to 11 and 119 bytes. Messages are captured only after the normal incoming-chat filter accepts them, plus the local player's own displayed messages. Playback inserts them into the normal message list at their recorded frame without sending network traffic.

Game INI bytes are losslessly mapped through Latin-1 for the UTF-8 frontend.
Private raw setup bytes drive playback. The map conversion is reversed and its
original-byte digest checked before writing `spawnmap.ini`.

Native header length is `754 + 29*PlayerCount`. Session's fixed prefix is 53
bytes, followed by player records and remaining native header fields. Event
blocks contain a signed int32 count followed by count 20-byte EventClass objects.
An EXIT event (type 16) whose data starts with ASCII `DROP` is not from the game's
queue. The recorder adds it when a player loses connection, and playback passes
"connection lost" to the departure handler. `Ip` values in the stored `spawn.ini`
have every digit set to 0. Skirmish writes frame zero twice. A check sample corresponds to each Queue_AI
entry, so repeated frame zero is intentional. Check count is the exact playback
ending boundary; raw event streams have no standalone ending marker.

Limits: 32 MiB original setup/map each, 64 MiB frontend UTF-8 each, 256 MiB raw
events, 64 MiB checks, 64 MiB raw chat, 512 MiB entire file. Files must be finalized, contiguous,
correctly hashed and built for the installed executable. Native event type,
house, count and per-frame bounds are checked before execution.


## Interrupted recording journal

While recording, the game also writes `native-replay-recovery.journal` beside
the replay output. Its header is three little-endian uint32 values: magic
`RAJ1` (0x314A4152), journal version 1, and UTF-8 target-path byte length,
followed by the relative target path.

Each record has a uint32 type and uint32 payload length, followed by its payload:

| Type | Payload |
| --- | --- |
| 1 | Raw native event bytes |
| 2 | One 12-byte frame/RNG/CRC sample |
| 3 | One encoded chat record |
| 4 | Four uint32 values: cumulative event bytes, check bytes, chat bytes, and frame |
| 5 | Committed-checkpoint frame (uint32), written only after type 4 and all preceding data have been flushed |

A type-4 checkpoint is flushed after the first complete frame and then every 300
frames. A type-5 commit record follows that flush; recovery accepts only committed
checkpoints. On the next game startup,
the recorder scans for the last complete checkpoint, truncates the incomplete
compressed payload in the target replay, rebuilds the three compressed streams,
writes their hashes and offsets, and writes the completion marker last. Data after
the last durable checkpoint is discarded. A completed replay whose journal was
not yet deleted is recognized and the stale journal is removed. An invalid or
unrecoverable journal, or one recorded by a different executable, is retained and
reported; it is never silently overwritten.

Playback requires an exact SHA-256 match for the recording executable. A replay
is tied to the precise RA1 binary that created it; there is no cross-build
compatibility promise. The earlier version-2/version-3 formats were tester-only
development formats and may be changed or removed before public release.

The metadata schema and RA1 event ABI have independent versions. Keeping a
client-readable envelope does not imply command-stream compatibility with YR,
unmodified Westwood recordings, CO2's rebuilt C++ executable, or the retired
RA1R launcher prototype.
