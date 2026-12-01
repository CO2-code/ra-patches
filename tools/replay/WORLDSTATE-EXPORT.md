# RA1 replay world-state export

The exporter is called from `src/replay-native-hooks.asm` (`0x528EDC`) only during native replay playback (`NativeReplay_ModeValue == 2` and `pb_seeking == 0`). It never runs during live gameplay, recording (`NativeReplay_ModeValue == 1`), or fast-seeking, performs only read-only memory inspection, and appends one JSON object per line to `worldstate-export.jsonl` once every 60 simulation frames.

## Snapshot schema

Top-level fields (`version: 1`):

- `schema`: `"RARPP.WorldStateExport"`
- `version`: `1`
- `frame`: RA1 simulation frame (`frame % 60 == 0`).
- `snapshotKind`: `"object-pool-full"`
- `objectsComplete`: `true`
- `objects`: active, non-limbo entries from the five object pools (`aircraft`, `buildings`, `infantry`, `units`, `vessels`).
- `houses`: active `HouseClass` records.

### Object fields

- `pool`, `rtti`, `id`, `typeId`, `ownerHouseId`, `xLepton`, `yLepton`, `hp`, `maxHp`, `facing`, `turretFacing`, `mission`, `isInLimbo`.
- Unit harvesters (`rtti == 28 && typeId == 7`) also include `harvestLoad` (`0..100`) when bail limits are valid.
- Heap slots are validated against exact per-heap `FixedHeapClass` strides (including the patched `0x27A8` `HouseClass` stride from `src/ext/extended_houseclass.asm`).
- `ownerHouseId` preserves its existing meaning: it resolves `obj + 0x93` through the `HouseClass` heap and emits `house[HC_HousesType]` (`+0x41`), matching `houses[].houseType` rather than `houses[].id`.

### House fields

Existing fields (unchanged):
- `id` (`HouseClassPointers` index), `houseType` (`+0x41`), `color`, `name`, `credits`, `powerGenerated`, `powerConsumed`, `isDefeated`, `isSpectator`, `unitCount`, `buildingCount`, `infantryCount`, `vesselCount`, `aircraftCount`.

Added economy and alliance fields:
- `tiberium` (`+0x193`), `availableMoney` (`credits + tiberium`), `storageCapacity` (`+0x19B`), `spent` (`+0x173`), `harvested` (`+0x177`), `stolen` (`+0x17B`).
- `alliesMask` (`+0x174C` unsigned 32-bit `Allies` bitmask).
- `gpsActive` (`+0x44 & 0x08`, `HC_GPSActive`).

Added `UnitTrackerClass` fields (validated read-only, locally byte-swapped if `InNetworkFormat == 1`, summed with 64-bit overflow checking; invalid, negative, or overflowing trackers emit `null`):
- `ownedByType`: `{planes, infantry, units, buildings, vessels}` from the five `_BOUGHT` trackers (`+0x19F..+0x1AF`, representing current owned counts rather than cumulative built counts).
- `kills`: `{planes, infantry, units, buildings, vessels}` from the five `_KILLED` trackers (`+0x1B3..+0x1C3`).
- `buildingsCaptured`: sum of `+0x1C7` tracker.
- `cratesFound`: sum of `+0x1CB` tracker.

Added `production` array (`FactoryClass` heap at `0x0065D948`, stride `0x2E`, linked from `HouseClass` slots `+0x1EB, +0x1EF, +0x1F3, +0x1F7, +0x1FB`):
- Active slots emit `{category, rtti, typeId, specialItem, stage, maxStage, progressPct, balance, isSuspended}`.
- `FactoryClass::Object` (`+0x22`) is deliberately kept in limbo (`IsInLimbo`) while constructing, so limbo exclusion is not applied when resolving its `typeId`.
- `SpecialItem` (`+0x26 >= 0`) entries are emitted with `rtti: null` and `typeId: null` when `Object` is null.

## Known limitations

- **External `"version": 1` consumer compatibility is unverified**: no parser or consumer of `RARPP.WorldStateExport` exists in this repository, so whether downstream tools tolerate additive fields under `version: 1` has not been verified.
- **`ownerHouseId` / `houseType` country collisions**: because `ownerHouseId` emits `HC_HousesType` (`ActLike`, `+0x41`), multiple players selecting the same country share the same `houseType` / `ownerHouseId` value.
- **`UnitTrackerClass` session and match-end behavior**: `src/spawner_stats.asm` skips `Increment_Unit_Total` / `Decrement_Unit_Total` when `Session == 0` (singleplayer). In multiplayer match-end frames after `Send_Statistics_Packet`, `_BOUGHT` trackers are cleared and repopulated with surviving map objects and all 12 trackers remain in network byte order (`InNetworkFormat == 1`).
- **Remaining unexported state**: projectiles, animations/death effects, terrain/shroud/fog state, and multi-item sidebar queues beyond the five active `FactoryClass` slots are not exported. `.rarp` recording, playback, controls, and checksum streams remain untouched.

## Build and test

1. Build the patch using the repository's existing Win32 toolchain (`Makefile` / `tools/replay/build_test_binary.py`).
2. Put the resulting patched game binary in a test RA1 directory.
3. Launch a native `.rarp` replay through the existing playback path.
4. After frame 60, inspect `worldstate-export.jsonl` beside the game executable and validate each line as standalone JSON.
