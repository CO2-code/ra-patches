#include <windows.h>
#include <stdint.h>
#include "houseclass.h"

// Spectator / replay live stats, drawn inside SidebarClass::Draw_It (hook in
// src/spectator.asm). Called with all registers saved, once per sidebar redraw.
//
// One card per player, text in the player's own colour:
//
//                         14 alive
//   SoulTaker          4120 $
//                          3 killed
//
// alive  = units currently on the map (vehicles + infantry + vessels + aircraft;
//          buildings are not counted)
// killed = enemy units destroyed so far (same four categories)
// money  = Credits + Tiberium, the sum the engine uses in
//          HouseClass::Available_Money (EA source: HOUSE.CPP)
//
// Defeated players are drawn in grey. With more than 4 players the 3-row cards
// no longer fit above the sidebar strips, so each card becomes 2 rows (name and
// money, then alive and killed side by side) and the row pitch shrinks to fit.

// This file only touches fixed retail RA95 addresses (house table, sidebar strip
// position, Fancy_Text_Print) and no patch-defined variables such as HumanPlayers or
// SideBarPanelLeftPosX. That lets the very same code link into the full Makefile
// build AND into the additive replay build (tools/replay/build_test_binary.py),
// which patches the shipped package exe whose own DrawLiveStats is the old panel.

#define STATS_ADDR_HOUSE_COUNT  0x0065D9A0u // number of entries in the house table
#define STATS_ADDR_HOUSE_PTRS   0x0065D9C8u // pointer to the table of HouseClass pointers
#define STATS_ADDR_SIDEBAR_X    0x0066929Fu // Map + 0x104F: left sidebar strip X (== SideBarPanelLeftPosX)
#define STATS_ADDR_FANCY_PRINT  0x004AE8C0u // Fancy_Text_Print (cdecl)
#define STATS_FIRST_MULTI_HOUSE 12          // Multi1, the first multiplayer house

typedef void (*FancyTextPrintFn)(const char *format, unsigned x, unsigned y, int *remap,
                                 unsigned backColor, int printType, ...);
#define Fancy_Text_Print ((FancyTextPrintFn)STATS_ADDR_FANCY_PRINT)

#define STATS_TOP_Y         177     // first row, just below the radar/buttons
#define STATS_MAX_HEIGHT    120     // up to where the sidebar strips start

#define PRINT_LEFT          0x4046  // TPF_USE_GRAD_PAL | TPF_FULLSHADOW | TPF_6PT_GRAD
#define PRINT_RIGHT         0x4216  // TPF_USE_GRAD_PAL | TPF_RIGHT | TPF_NOSHADOW | TPF_6PT_GRAD

#define BACK_COLOR          0x0C    // black

#define DEAD_FLAG           0x01    // HC_FLAGS2 bit 0 (HC_Defeated)

static int GetTotals(int *typePointer);
static int *GetPlayerRemapControlType(int *housePointer);
static int *GetStatsHouse(int slot);
static int CountActivePlayers(void);
static int UnitsAlive(int *house);
static int UnitsKilled(int *house);

void DrawLiveStats()
{
    int *greyRemap = (void *)0x00666E8A; // the grey colour scheme (ColorRemaps[5])
    int sidebarX = *(volatile int *)STATS_ADDR_SIDEBAR_X;
    int xLeft = sidebarX - 16;
    int xRight = sidebarX + 143;

    int players = CountActivePlayers();
    if (players == 0) return;

    int compact = players > 4;
    int rowsPerCard = compact ? 2 : 3;
    int cardGap = compact ? 0 : 3;
    int rowHeight = 8;

    // Shrink the row pitch if the cards would run into the strips.
    while (rowHeight > 6 && players * (rowsPerCard * rowHeight + cardGap) > STATS_MAX_HEIGHT)
        rowHeight--;

    int y = STATS_TOP_Y;

    for (int slot = 0; slot < 8; slot++)
    {
        int *house = GetStatsHouse(slot);
        if (!house) continue;

        // Defeated players keep their card but lose their colour.
        uint8_t flags = *((uint8_t *)house + HC_FLAGS2);
        int *remap = (flags & DEAD_FLAG) ? greyRemap : GetPlayerRemapControlType(house);

        char *playerName = (void *)house + HC_PLAYER_NAME;
        int money = *(int *)((void *)house + HC_Credits) + *(int *)((void *)house + HC_Tiberium);
        int alive = UnitsAlive(house);
        int killed = UnitsKilled(house);

        if (compact)
        {
            Fancy_Text_Print(playerName, xLeft, y, remap, BACK_COLOR, PRINT_LEFT);
            Fancy_Text_Print("%d $", xRight, y, remap, BACK_COLOR, PRINT_RIGHT, money);
            y += rowHeight;

            Fancy_Text_Print("%d alive", xLeft, y, remap, BACK_COLOR, PRINT_LEFT, alive);
            Fancy_Text_Print("%d killed", xRight, y, remap, BACK_COLOR, PRINT_RIGHT, killed);
            y += rowHeight;
        }
        else
        {
            Fancy_Text_Print("%d alive", xRight, y, remap, BACK_COLOR, PRINT_RIGHT, alive);
            y += rowHeight;

            Fancy_Text_Print(playerName, xLeft, y, remap, BACK_COLOR, PRINT_LEFT);
            Fancy_Text_Print("%d $", xRight, y, remap, BACK_COLOR, PRINT_RIGHT, money);
            y += rowHeight;

            Fancy_Text_Print("%d killed", xRight, y, remap, BACK_COLOR, PRINT_RIGHT, killed);
            y += rowHeight;
        }

        y += cardGap;
    }
}

// The house shown on card slot 0..7 (Multi1..Multi8), or NULL if that slot has no
// real player: not in the table, not active, not human, or a spectator.
static int *GetStatsHouse(int slot)
{
    unsigned count = *(volatile unsigned *)STATS_ADDR_HOUSE_COUNT;
    int **houses = *(int ***)STATS_ADDR_HOUSE_PTRS;
    unsigned index = STATS_FIRST_MULTI_HOUSE + slot;
    if (!houses || index >= count) return 0;

    int *house = houses[index];
    if (!house) return 0;

    uint8_t flags = *((uint8_t *)house + HC_FLAGS1);
    if ((flags & (HC_IsActive | HC_IsHuman)) != (HC_IsActive | HC_IsHuman)) return 0;
    if (*(int *)((uint8_t *)house + HC_IS_SPECTATOR)) return 0;
    return house;
}

static int CountActivePlayers(void)
{
    int count = 0;
    for (int slot = 0; slot < 8; slot++)
        if (GetStatsHouse(slot)) count++;
    return count;
}

// Units currently alive on the map: vehicles + infantry + vessels + aircraft.
static int UnitsAlive(int *house)
{
    return *(int *)((void *)house + HC_CurrentUnitCount)
         + *(int *)((void *)house + HC_CurrentInfantryCount)
         + *(int *)((void *)house + HC_CurrentVesselCount)
         + *(int *)((void *)house + HC_CurrentAircraftCount);
}

// Units this house has destroyed: vehicles + infantry + vessels + aircraft.
static int UnitsKilled(int *house)
{
    return GetTotals((void *)house + HC_UNITS_KILLED)
         + GetTotals((void *)house + HC_INFANTRY_KILLED)
         + GetTotals((void *)house + HC_VESSELS_KILLED)
         + GetTotals((void *)house + HC_PLANES_KILLED);
}

static int GetTotals(int *typePointer)
{
    // UnitTrackerClass layout (EA UTRACKER.H): +0 totals array pointer, +4 entry count.
    // Read directly instead of calling the Watcom-convention Get_All_Totals.
    int *tracker = (int *)*typePointer;
    if (!tracker) return 0; // tracker not allocated (e.g. no vessel tracker)
    int *typeArray = (int *)tracker[0];
    int length = tracker[1];
    if (!typeArray || length < 0 || length > 256) return 0;
    int result = 0;
    for (int i = 0; i < length; i++) result += typeArray[i];
    return result;
}

static int *GetPlayerRemapControlType(int *housePointer)
{
    uint8_t *color = (void *)housePointer + HC_PLAYER_COLOR;
    int *result = (void *)0x00666908 + (*color * 282);
    return result;
}
