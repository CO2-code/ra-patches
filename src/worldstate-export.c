#include <windows.h>
#include <stdint.h>
#include "houseclass.h"

#define WS_OBJECT_LIMIT 4096u
#define WS_FACTORY_MAX_STAGE 54
#define WS_MAX_UNIT_TRACKER_COUNT 256u

#define WS_ADDR_GAME_ACTIVE 0x00669924u
#define WS_ADDR_FRAME 0x006680C4u
#define WS_ADDR_HOUSE_COUNT 0x0065D9A0u
#define WS_ADDR_HOUSE_PTRS 0x0065D9C8u
#define WS_ADDR_HOUSE_HEAP 0x006017F0u
#define WS_ADDR_FACTORY_HEAP 0x0065D948u
#define WS_ADDR_BUILDING_CENTER_TABLE 0x005FEBB0u
#define WS_ADDR_HARVESTER_MAX_BAILS 0x00666884u

#define WS_STRIDE_HOUSE 0x27A8u
#define WS_STRIDE_AIRCRAFT_TYPE 0x19Du
#define WS_STRIDE_BUILDING_TYPE 0x207u
#define WS_STRIDE_INFANTRY_TYPE 0x1A2u
#define WS_STRIDE_UNIT_TYPE 0x19Eu
#define WS_STRIDE_VESSEL_TYPE 0x19Eu
#define WS_STRIDE_FACTORY 0x2Eu

#define WS_HC_ALLIES 0x174Cu
#define WS_HC_FACTORY_AIRCRAFT 0x1EBu
#define WS_HC_FACTORY_INFANTRY 0x1EFu
#define WS_HC_FACTORY_UNIT 0x1F3u
#define WS_HC_FACTORY_VESSEL 0x1F7u
#define WS_HC_FACTORY_BUILDING 0x1FBu

#define WS_RTTI_AIRCRAFT 1u
#define WS_RTTI_BUILDING 5u
#define WS_RTTI_FACTORY 10u
#define WS_RTTI_INFANTRY 13u
#define WS_RTTI_UNIT 28u
#define WS_RTTI_VESSEL 30u

typedef HANDLE (WINAPI *WorldStateCreateFileA)(LPCSTR, DWORD, DWORD, LPSECURITY_ATTRIBUTES, DWORD, DWORD, HANDLE);
typedef BOOL (WINAPI *WorldStateWriteFile)(HANDLE, LPCVOID, DWORD, LPDWORD, LPOVERLAPPED);
typedef BOOL (WINAPI *WorldStateCloseHandle)(HANDLE);
typedef DWORD (WINAPI *WorldStateSetFilePointer)(HANDLE, LONG, PLONG, DWORD);

static char output[32768];
static unsigned output_size;
static int output_failed;
static int export_started;
static uint32_t last_frame;
static unsigned object_count;
static HANDLE active_file = INVALID_HANDLE_VALUE;

static void flush_buffer(void) {
    WorldStateWriteFile write_file = *(WorldStateWriteFile *)(uintptr_t)0x5E6684u;
    DWORD written = 0;
    if (output_failed || !output_size) return;
    if (active_file == INVALID_HANDLE_VALUE ||
        !write_file(active_file, output, output_size, &written, 0) ||
        written != output_size) {
        output_failed = 1;
    }
    output_size = 0;
}

static void put_char(char c) {
    if (output_failed) return;
    if (output_size >= sizeof(output) - 2) {
        flush_buffer();
        if (output_failed) return;
    }
    output[output_size++] = c;
}

static void put_text(const char *s) {
    while (*s && !output_failed) put_char(*s++);
}

static void put_unsigned(uint32_t value) {
    char digits[12];
    unsigned count = 0;
    do {
        digits[count++] = (char)('0' + value % 10u);
        value /= 10u;
    } while (value && count < sizeof(digits));
    while (count) put_char(digits[--count]);
}

static void put_signed(int32_t value) {
    if (value < 0) {
        put_char('-');
        put_unsigned((uint32_t)(-(value + 1)) + 1u);
    } else {
        put_unsigned((uint32_t)value);
    }
}

static uint32_t divmod10_u64(uint64_t *value) {
    uint64_t q = 0;
    uint32_t rem = 0;
    int bit;
    for (bit = 63; bit >= 0; bit--) {
        rem = (rem << 1) | (uint32_t)((*value >> bit) & 1u);
        if (rem >= 10u) {
            rem -= 10u;
            q |= (1ull << bit);
        }
    }
    *value = q;
    return rem;
}

static void put_signed64(int64_t value) {
    char digits[24];
    unsigned count = 0;
    uint64_t mag;
    if (value < 0) {
        put_char('-');
        mag = (uint64_t)(-(value + 1)) + 1ull;
    } else {
        mag = (uint64_t)value;
    }
    do {
        digits[count++] = (char)('0' + divmod10_u64(&mag));
    } while (mag && count < sizeof(digits));
    while (count) put_char(digits[--count]);
}

static void put_string(const char *s) {
    put_char('"');
    if (s) {
        while (*s && !output_failed) {
            unsigned char c = (unsigned char)*s++;
            if (c == '"' || c == '\\') {
                put_char('\\');
                put_char((char)c);
            } else if (c >= 32) {
                put_char((char)c);
            } else {
                put_char('?');
            }
        }
    }
    put_char('"');
}

static void put_string_limit(const char *s, unsigned limit) {
    put_char('"');
    while (s && limit-- && *s && !output_failed) {
        unsigned char c = (unsigned char)*s++;
        if (c == '"' || c == '\\') {
            put_char('\\');
            put_char((char)c);
        } else if (c >= 32) {
            put_char((char)c);
        } else {
            put_char('?');
        }
    }
    put_char('"');
}

static const unsigned char *resolve_heap_slot(
    const unsigned char *heap,
    int32_t ccptr_id,
    uint32_t expected_stride) {
    uint32_t stride;
    uint32_t total;
    const unsigned char *buffer;
    if (!heap || ccptr_id < 0 || expected_stride == 0u) return 0;
    stride = *(const uint32_t *)(heap + 0x04);
    total = *(const uint32_t *)(heap + 0x08);
    buffer = *(const unsigned char * const *)(heap + 0x10);
    if (stride != expected_stride || !buffer || (uint32_t)ccptr_id >= total) return 0;
    return buffer + (uint32_t)ccptr_id * stride;
}

static const unsigned char *resolve_indirect_heap_slot(
    uint32_t heap_ptr_addr,
    int32_t ccptr_id,
    uint32_t expected_stride) {
    const unsigned char *heap = *(const unsigned char * const *)(uintptr_t)heap_ptr_addr;
    return resolve_heap_slot(heap, ccptr_id, expected_stride);
}

static int resolve_techno_type_id(
    uint8_t rtti,
    const unsigned char *obj,
    int32_t *out_type_id,
    const unsigned char **out_type_ptr) {
    uint32_t class_offset;
    uint32_t type_heap_addr;
    uint32_t expected_stride;
    uint32_t type_enum_offset;
    const unsigned char *type_ptr;
    if (!obj || !out_type_id) return 0;
    switch (rtti) {
        case WS_RTTI_AIRCRAFT:
            class_offset = 0x146u;
            type_heap_addr = 0x00601820u;
            expected_stride = WS_STRIDE_AIRCRAFT_TYPE;
            type_enum_offset = 0x196u;
            break;
        case WS_RTTI_BUILDING:
            class_offset = 0x0CDu;
            type_heap_addr = 0x0060181Cu;
            expected_stride = WS_STRIDE_BUILDING_TYPE;
            type_enum_offset = 0x1A4u;
            break;
        case WS_RTTI_INFANTRY:
            class_offset = 0x141u;
            type_heap_addr = 0x00601824u;
            expected_stride = WS_STRIDE_INFANTRY_TYPE;
            type_enum_offset = 0x196u;
            break;
        case WS_RTTI_UNIT:
            class_offset = 0x15Cu;
            type_heap_addr = 0x00601830u;
            expected_stride = WS_STRIDE_UNIT_TYPE;
            type_enum_offset = 0x196u;
            break;
        case WS_RTTI_VESSEL:
            class_offset = 0x15Cu;
            type_heap_addr = 0x00601834u;
            expected_stride = WS_STRIDE_VESSEL_TYPE;
            type_enum_offset = 0x196u;
            break;
        default:
            return 0;
    }
    type_ptr = resolve_indirect_heap_slot(
        type_heap_addr,
        *(const int32_t *)(obj + class_offset),
        expected_stride
    );
    if (!type_ptr) return 0;
    *out_type_id = (int32_t)*(const int8_t *)(type_ptr + type_enum_offset);
    if (out_type_ptr) *out_type_ptr = type_ptr;
    return 1;
}

static uint32_t bswap32_u(uint32_t v) {
    return ((v & 0x000000FFu) << 24) |
           ((v & 0x0000FF00u) << 8) |
           ((v & 0x00FF0000u) >> 8) |
           ((v & 0xFF000000u) >> 24);
}

static int read_unit_tracker_sum(
    const unsigned char *house,
    uint32_t tracker_offset,
    uint32_t expected_count,
    int32_t *out_sum) {
    const unsigned char *tracker;
    const uint32_t *data;
    uint32_t count;
    uint32_t in_net;
    uint64_t acc = 0;
    uint32_t idx;
    if (!house || !out_sum || expected_count == 0u || expected_count > WS_MAX_UNIT_TRACKER_COUNT) {
        return 0;
    }
    tracker = *(const unsigned char * const *)(house + tracker_offset);
    if (!tracker) return 0;
    data = *(const uint32_t * const *)(tracker + 0x00);
    count = *(const uint32_t *)(tracker + 0x04);
    in_net = *(const uint32_t *)(tracker + 0x08);
    if (!data || count != expected_count || in_net > 1u) return 0;
    for (idx = 0; idx < count; idx++) {
        uint32_t raw = data[idx];
        int32_t val;
        if (in_net) raw = bswap32_u(raw);
        val = (int32_t)raw;
        if (val < 0) return 0;
        if ((uint64_t)(uint32_t)val > 0x7FFFFFFFull - acc) return 0;
        acc += (uint64_t)(uint32_t)val;
    }
    *out_sum = (int32_t)acc;
    return 1;
}

static void put_tracker_sum_or_null(
    const unsigned char *house,
    uint32_t tracker_offset,
    uint32_t expected_count) {
    int32_t sum = 0;
    if (read_unit_tracker_sum(house, tracker_offset, expected_count, &sum)) {
        put_signed(sum);
    } else {
        put_text("null");
    }
}

static void emit_house_production(const unsigned char *house) {
    static const struct {
        const char *category;
        uint32_t slot_offset;
    } slots[5] = {
        {"aircraft", WS_HC_FACTORY_AIRCRAFT},
        {"infantry", WS_HC_FACTORY_INFANTRY},
        {"unit", WS_HC_FACTORY_UNIT},
        {"vessel", WS_HC_FACTORY_VESSEL},
        {"building", WS_HC_FACTORY_BUILDING}
    };
    const unsigned char *factory_heap = (const unsigned char *)(uintptr_t)WS_ADDR_FACTORY_HEAP;
    unsigned emitted = 0;
    unsigned s;

    put_text("[");
    for (s = 0; s < 5u && !output_failed; s++) {
        int32_t ccptr_id = *(const int32_t *)(house + slots[s].slot_offset);
        const unsigned char *factory;
        const unsigned char *prod_obj;
        int32_t stage;
        int32_t balance;
        int32_t special_item;
        int32_t progress_pct;
        int is_suspended;
        int32_t rtti_out = -1;
        int32_t type_id = -1;
        int32_t special_out = -1;

        if (ccptr_id < 0) continue;
        factory = resolve_heap_slot(factory_heap, ccptr_id, WS_STRIDE_FACTORY);
        if (!factory) continue;
        if (factory[0x11] != WS_RTTI_FACTORY) continue;
        if (!(factory[0x16] & 0x01u)) continue; /* !IsActive */
        if (*(const unsigned char * const *)(factory + 0x2A) != house) continue;

        stage = *(const int32_t *)(factory + 0x00);
        if (stage < 0 || stage > WS_FACTORY_MAX_STAGE) continue;

        is_suspended = (factory[0x16] & 0x02u) ? 1 : 0;
        balance = *(const int32_t *)(factory + 0x1A);
        prod_obj = *(const unsigned char * const *)(factory + 0x22);
        special_item = *(const int32_t *)(factory + 0x26);

        if (prod_obj) {
            uint8_t obj_rtti = prod_obj[0x00];
            if (!(prod_obj[0x0D] & 0x01u)) continue; /* !IsActive (limbo is expected here) */
            rtti_out = (int32_t)obj_rtti;
            if (!resolve_techno_type_id(obj_rtti, prod_obj, &type_id, 0)) {
                type_id = -1;
            }
            if (special_item >= 0) {
                special_out = special_item;
            }
        } else if (special_item >= 0) {
            special_out = special_item;
        } else {
            continue;
        }

        progress_pct = (stage * 100) / WS_FACTORY_MAX_STAGE;

        if (emitted++) put_char(',');
        put_text("{\"category\":");
        put_string(slots[s].category);
        put_text(",\"rtti\":");
        if (rtti_out >= 0) put_signed(rtti_out); else put_text("null");
        put_text(",\"typeId\":");
        if (type_id >= 0) put_signed(type_id); else put_text("null");
        put_text(",\"specialItem\":");
        if (special_out >= 0) put_signed(special_out); else put_text("null");
        put_text(",\"stage\":");
        put_signed(stage);
        put_text(",\"maxStage\":");
        put_signed(WS_FACTORY_MAX_STAGE);
        put_text(",\"progressPct\":");
        put_signed(progress_pct);
        put_text(",\"balance\":");
        put_signed(balance);
        put_text(",\"isSuspended\":");
        put_text(is_suspended ? "true" : "false");
        put_char('}');
    }
    put_text("]");
}

static void emit_pool(
    const char *pool,
    uint8_t expected_rtti,
    uint32_t active_count_addr,
    uint32_t active_ptrs_addr,
    int32_t turret_offset) {
    uint32_t active_count = *(const volatile uint32_t *)(uintptr_t)active_count_addr;
    const unsigned char * const *active_ptrs = *(const unsigned char * const * const *)(uintptr_t)active_ptrs_addr;
    uint32_t i;
    if (!active_ptrs || !active_count || active_count > WS_OBJECT_LIMIT) return;
    for (i = 0; i < active_count && !output_failed; i++) {
        const unsigned char *obj = active_ptrs[i];
        const unsigned char *type_ptr = 0;
        const unsigned char *house_ptr;
        uint32_t coord;
        int32_t x_lepton;
        int32_t y_lepton;
        int32_t type_id = -1;
        int32_t owner_house_id = -1;
        int32_t hp;
        int32_t max_hp = -1;
        int32_t turret_facing = -1;
        int32_t mission;
        int has_turret = 0;

        if (!obj) continue;
        if (obj[0x00] != expected_rtti) continue;
        if (!(obj[0x0D] & 0x01)) continue; /* !IsActive */
        if (obj[0x15] & 0x08) continue;    /* IsInLimbo */

        coord = *(const uint32_t *)(obj + 0x05);
        x_lepton = (int32_t)(coord & 0xFFFFu);
        y_lepton = (int32_t)((coord >> 16) & 0xFFFFu);

        if (resolve_techno_type_id(expected_rtti, obj, &type_id, &type_ptr) && type_ptr) {
            max_hp = (int32_t)*(const uint16_t *)(type_ptr + 0x12A);
            has_turret = (type_ptr[0x139] & 0x40) ? 1 : 0;
            if (expected_rtti == WS_RTTI_BUILDING && coord != 0u) {
                uint8_t bsize = type_ptr[0x1B2];
                if (bsize < 9u) {
                    uint32_t center_off = ((const uint32_t *)(uintptr_t)WS_ADDR_BUILDING_CENTER_TABLE)[bsize];
                    x_lepton += (int32_t)(int16_t)(center_off & 0xFFFFu);
                    y_lepton += (int32_t)(int16_t)(center_off >> 16);
                }
            }
        }

        house_ptr = resolve_indirect_heap_slot(
            WS_ADDR_HOUSE_HEAP,
            *(const int32_t *)(obj + 0x93),
            WS_STRIDE_HOUSE
        );
        if (house_ptr && house_ptr[HC_HousesType] < 20u) {
            owner_house_id = (int32_t)house_ptr[HC_HousesType];
        }

        hp = (int32_t)*(const int16_t *)(obj + 0x25);
        mission = (int32_t)*(const int8_t *)(obj + 0x27);
        if (has_turret && turret_offset >= 0) {
            turret_facing = (int32_t)obj[(uint32_t)turret_offset];
        }

        if (object_count++) put_char(',');
        put_text("{\"pool\":");
        put_string(pool);
        put_text(",\"rtti\":");
        put_unsigned((uint32_t)expected_rtti);
        put_text(",\"id\":");
        put_signed(*(const int32_t *)(obj + 0x01));
        put_text(",\"typeId\":");
        if (type_id >= 0) put_signed(type_id); else put_text("null");
        put_text(",\"ownerHouseId\":");
        if (owner_house_id >= 0) put_signed(owner_house_id); else put_text("null");
        put_text(",\"xLepton\":");
        put_signed(x_lepton);
        put_text(",\"yLepton\":");
        put_signed(y_lepton);
        put_text(",\"hp\":");
        put_signed(hp);
        put_text(",\"maxHp\":");
        if (max_hp > 0) put_signed(max_hp); else put_text("null");
        put_text(",\"facing\":");
        put_unsigned((uint32_t)obj[0xBA]);
        put_text(",\"turretFacing\":");
        if (turret_facing >= 0) put_signed(turret_facing); else put_text("null");
        put_text(",\"mission\":");
        put_signed(mission);
        put_text(",\"isInLimbo\":false");

        if (expected_rtti == WS_RTTI_UNIT && type_id == 7) {
            int32_t bails = *(const int32_t *)(obj + 0x165);
            int32_t max_bails = *(const volatile int32_t *)(uintptr_t)WS_ADDR_HARVESTER_MAX_BAILS;
            if (max_bails > 0 && max_bails <= 1024 && bails >= 0 && bails <= max_bails * 2) {
                int32_t load_pct = (bails * 100) / max_bails;
                if (load_pct > 100) load_pct = 100;
                put_text(",\"harvestLoad\":");
                put_signed(load_pct);
            }
        }

        put_char('}');
    }
}

void WorldState_ExportSnapshot(void) {
    WorldStateCreateFileA create_file = *(WorldStateCreateFileA *)(uintptr_t)0x5E658Cu;
    WorldStateCloseHandle close_handle = *(WorldStateCloseHandle *)(uintptr_t)0x5E6580u;
    WorldStateSetFilePointer set_file_pointer = *(WorldStateSetFilePointer *)(uintptr_t)0x5E6668u;
    size_t i;
    unsigned count = 0;
    uint32_t frame = *(const volatile uint32_t *)(uintptr_t)WS_ADDR_FRAME;
    size_t house_count = *(const volatile size_t *)(uintptr_t)WS_ADDR_HOUSE_COUNT;
    void * const *houses = *(void * const * const *)(uintptr_t)WS_ADDR_HOUSE_PTRS;

    if (!*(const volatile uint32_t *)(uintptr_t)WS_ADDR_GAME_ACTIVE) return;
    if (frame < last_frame) export_started = 0;
    last_frame = frame;
    if ((frame % 60u) != 0u) return;

    active_file = create_file(
        "worldstate-export.jsonl",
        GENERIC_WRITE,
        FILE_SHARE_READ,
        0,
        export_started ? OPEN_ALWAYS : CREATE_ALWAYS,
        FILE_ATTRIBUTE_NORMAL,
        0
    );
    if (active_file == INVALID_HANDLE_VALUE) return;
    set_file_pointer(active_file, 0, 0, FILE_END);

    output_size = 0;
    output_failed = 0;
    object_count = 0;

    put_text("{\"schema\":\"RARPP.WorldStateExport\",\"version\":1,\"frame\":");
    put_unsigned(frame);
    put_text(",\"snapshotKind\":\"object-pool-full\",\"objectsComplete\":true,\"objects\":[");

    emit_pool("aircraft", WS_RTTI_AIRCRAFT, 0x0065D824u, 0x0065D84Cu, -1);
    emit_pool("buildings", WS_RTTI_BUILDING, 0x0065D8BCu, 0x0065D8E4u, 0xBA);
    emit_pool("infantry", WS_RTTI_INFANTRY, 0x0065D9ECu, 0x0065DA14u, -1);
    emit_pool("units", WS_RTTI_UNIT, 0x0065DC4Cu, 0x0065DC74u, 0x178);
    emit_pool("vessels", WS_RTTI_VESSEL, 0x0065DC98u, 0x0065DCC0u, 0x176);

    put_text("],\"houses\":[");
    for (i = 0; houses && i < house_count && i < 20u && !output_failed; i++) {
        const unsigned char *house = (const unsigned char *)houses[i];
        unsigned char flags;
        int32_t tiberium;
        int32_t credits;
        int64_t available_money;
        int32_t storage_capacity;
        int32_t spent;
        int32_t harvested;
        int32_t stolen;
        uint32_t allies_mask;
        int gps_active;

        if (!house) continue;
        flags = house[HC_FLAGS1];
        if (!(flags & HC_IsActive)) continue;

        tiberium = *(const int32_t *)(house + HC_Tiberium);
        credits = *(const int32_t *)(house + HC_Credits);
        available_money = (int64_t)credits + (int64_t)tiberium;
        storage_capacity = *(const int32_t *)(house + HC_Storage_Cap);
        spent = *(const int32_t *)(house + HC_Spent);
        harvested = *(const int32_t *)(house + HC_Harvested);
        stolen = *(const int32_t *)(house + HC_Stolen);
        allies_mask = *(const uint32_t *)(house + WS_HC_ALLIES);
        gps_active = (house[HC_FLAGS3] & HC_GPSActive) ? 1 : 0;

        if (count++) put_char(',');
        put_text("{\"id\":");
        put_unsigned((uint32_t)i);
        put_text(",\"houseType\":");
        put_unsigned(house[HC_HousesType]);
        put_text(",\"color\":");
        put_unsigned(house[HC_PLAYER_COLOR]);
        put_text(",\"name\":");
        put_string_limit((const char *)(house + HC_PLAYER_NAME), 12u);
        put_text(",\"credits\":");
        put_signed(credits);
        put_text(",\"tiberium\":");
        put_signed(tiberium);
        put_text(",\"availableMoney\":");
        put_signed64(available_money);
        put_text(",\"storageCapacity\":");
        put_signed(storage_capacity);
        put_text(",\"spent\":");
        put_signed(spent);
        put_text(",\"harvested\":");
        put_signed(harvested);
        put_text(",\"stolen\":");
        put_signed(stolen);
        put_text(",\"alliesMask\":");
        put_unsigned(allies_mask);
        put_text(",\"gpsActive\":");
        put_text(gps_active ? "true" : "false");
        put_text(",\"powerGenerated\":");
        put_signed(*(const int32_t *)(house + HC_Power));
        put_text(",\"powerConsumed\":");
        put_signed(*(const int32_t *)(house + HC_Drain));
        put_text(",\"isDefeated\":");
        put_text((house[HC_FLAGS2] & HC_Defeated) ? "true" : "false");
        put_text(",\"isSpectator\":");
        put_text(*(const uint8_t *)(house + HC_IS_SPECTATOR) ? "true" : "false");
        put_text(",\"unitCount\":");
        put_signed(*(const int32_t *)(house + HC_CurrentUnitCount));
        put_text(",\"buildingCount\":");
        put_signed(*(const int32_t *)(house + HC_CurrentBuildingCount));
        put_text(",\"infantryCount\":");
        put_signed(*(const int32_t *)(house + HC_CurrentInfantryCount));
        put_text(",\"vesselCount\":");
        put_signed(*(const int32_t *)(house + HC_CurrentVesselCount));
        put_text(",\"aircraftCount\":");
        put_signed(*(const int32_t *)(house + HC_CurrentAircraftCount));

        put_text(",\"ownedByType\":{\"planes\":");
        put_tracker_sum_or_null(house, HC_PLANES_BOUGHT, 7u);
        put_text(",\"infantry\":");
        put_tracker_sum_or_null(house, HC_INFANTRY_BOUGHT, 26u);
        put_text(",\"units\":");
        put_tracker_sum_or_null(house, HC_UNITS_BOUGHT, 22u);
        put_text(",\"buildings\":");
        put_tracker_sum_or_null(house, HC_BUILDINGS_BOUGHT, 87u);
        put_text(",\"vessels\":");
        put_tracker_sum_or_null(house, HC_VESSELS_BOUGHT, 7u);

        put_text("},\"kills\":{\"planes\":");
        put_tracker_sum_or_null(house, HC_PLANES_KILLED, 7u);
        put_text(",\"infantry\":");
        put_tracker_sum_or_null(house, HC_INFANTRY_KILLED, 26u);
        put_text(",\"units\":");
        put_tracker_sum_or_null(house, HC_UNITS_KILLED, 22u);
        put_text(",\"buildings\":");
        put_tracker_sum_or_null(house, HC_BUILDINGS_KILLED, 87u);
        put_text(",\"vessels\":");
        put_tracker_sum_or_null(house, HC_VESSELS_KILLED, 7u);

        put_text("},\"buildingsCaptured\":");
        put_tracker_sum_or_null(house, HC_BUILDINGS_CAPTURED, 87u);
        put_text(",\"cratesFound\":");
        put_tracker_sum_or_null(house, HC_CRATESFOUND, 18u);

        put_text(",\"production\":");
        emit_house_production(house);
        put_char('}');
    }
    put_text("]}");

    if (!output_failed) {
        put_char('\n');
        flush_buffer();
    }
    close_handle(active_file);
    active_file = INVALID_HANDLE_VALUE;
    if (!output_failed) {
        export_started = 1;
    }
}
