#include <stdint.h>
#include "houseclass.h"

// Oil Pump income, RA2 / RA3 "tech oil derrick" style.
//
// The Oil Pump is the civilian V19 structure (STRUCT_PUMP). The stock game only
// gives it a burning animation; it never earns anything. With this patch every
// house that owns a live Oil Pump receives OIL_PUMP_INCOME credits per pump every
// OIL_PUMP_INTERVAL_FRAMES game frames, like the RA2 tech oil derrick.
// Neutral pumps pay nobody; capturing one with an Engineer (see src/oil_pump.asm,
// which makes V19 capturable) moves the income to the capturing house.
//
// Called from src/oil_pump.asm at the start of HouseClass::AI, which runs once per
// house per game frame. Everything here is a pure function of the frame counter
// and the game state, so every client (and every replay) computes the same result.

#define OIL_PUMP_STRUCT_TYPE        63      // STRUCT_PUMP in the BuildingType enum (EA DEFINES.H)
#define OIL_PUMP_INCOME             50      // credits per pump per payout
#define OIL_PUMP_INTERVAL_FRAMES    75      // 5 game seconds at the engine's 15 frames per second

#define OIL_ADDR_FRAME              0x006680C4u // global Frame counter
#define OIL_ADDR_BUILDING_COUNT     0x0065D8BCu // number of active buildings
#define OIL_ADDR_BUILDING_PTRS      0x0065D8E4u // pointer to the array of active BuildingClass pointers
#define OIL_ADDR_BUILDING_TYPE_HEAP 0x0060181Cu // BuildingTypeClass heap
#define OIL_ADDR_HOUSE_HEAP         0x006017F0u // HouseClass heap

#define OIL_BUILDING_LIMIT          4096u

// Offsets (same ones src/worldstate-export.c reads).
#define OBJ_RTTI                    0x00    // byte, 5 = RTTI_BUILDING
#define OBJ_FLAGS                   0x0D    // bit 0 = IsActive
#define OBJ_LIMBO_FLAGS             0x15    // bit 3 = IsInLimbo
#define OBJ_OWNER_HOUSE_ID          0x93    // CCPtr into the house heap
#define OBJ_STRENGTH                0x25    // int16 current hit points
#define BLD_CLASS_ID                0x0CD   // CCPtr into the building type heap
#define BTYPE_ENUM                  0x1A4   // int8, the STRUCT_ value

#define RTTI_BUILDING               5

static const unsigned char *Oil_ResolveCCPtr(uint32_t heapGlobalAddr, int32_t id)
{
    if (id < 0) return 0;
    const unsigned char *heap = *(const unsigned char * const *)heapGlobalAddr;
    if (!heap) return 0;
    uint32_t stride = *(const uint32_t *)(heap + 0x04);
    uint32_t total = *(const uint32_t *)(heap + 0x08);
    const unsigned char *buffer = *(const unsigned char * const *)(heap + 0x10);
    if (!buffer || stride < 16u || stride > 8192u || (uint32_t)id >= total) return 0;
    return buffer + (uint32_t)id * stride;
}

void OilPump_Pay(unsigned char *house)
{
    uint32_t frame = *(const volatile uint32_t *)OIL_ADDR_FRAME;
    if (frame == 0 || (frame % OIL_PUMP_INTERVAL_FRAMES) != 0) return;
    if (!house) return;
    if (house[HC_HousesType] == 10) return; // HOUSE_NEUTRAL
    if (house[HC_FLAGS2] & HC_Defeated) return;

    uint32_t count = *(const volatile uint32_t *)OIL_ADDR_BUILDING_COUNT;
    const unsigned char * const *buildings = *(const unsigned char * const * const *)OIL_ADDR_BUILDING_PTRS;
    if (!buildings || !count || count > OIL_BUILDING_LIMIT) return;

    int pumps = 0;
    for (uint32_t i = 0; i < count; i++)
    {
        const unsigned char *building = buildings[i];
        if (!building) continue;
        if (building[OBJ_RTTI] != RTTI_BUILDING) continue;
        if (!(building[OBJ_FLAGS] & 0x01)) continue;        // not active
        if (building[OBJ_LIMBO_FLAGS] & 0x08) continue;     // in limbo
        if (*(const int16_t *)(building + OBJ_STRENGTH) <= 0) continue; // destroyed

        const unsigned char *type = Oil_ResolveCCPtr(OIL_ADDR_BUILDING_TYPE_HEAP, *(const int32_t *)(building + BLD_CLASS_ID));
        if (!type || (int8_t)type[BTYPE_ENUM] != OIL_PUMP_STRUCT_TYPE) continue;

        const unsigned char *owner = Oil_ResolveCCPtr(OIL_ADDR_HOUSE_HEAP, *(const int32_t *)(building + OBJ_OWNER_HOUSE_ID));
        if (owner != house) continue;

        pumps++;
    }

    if (pumps > 0)
        *(int32_t *)(house + HC_Credits) += pumps * OIL_PUMP_INCOME;
}
