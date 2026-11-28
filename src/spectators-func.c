#include <windows.h>
#include <stdio.h>
#include "macros/patch.h"
#include "ra95.h"
#include "patch.h"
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

#define STATS_TOP_Y         177     // first row, just below the radar/buttons
#define STATS_MAX_HEIGHT    120     // up to where the sidebar strips start

#define PRINT_LEFT          0x4046  // TPF_USE_GRAD_PAL | TPF_FULLSHADOW | TPF_6PT_GRAD
#define PRINT_RIGHT         0x4216  // TPF_USE_GRAD_PAL | TPF_RIGHT | TPF_NOSHADOW | TPF_6PT_GRAD

#define BACK_COLOR          0x0C    // black

#define DEAD_FLAG           0x01    // HC_FLAGS2 bit 0 (HC_Defeated)

static int GetTotals(int *typePointer);
static int *GetPlayerRemapControlType(int *housePointer);
static int CountActivePlayers(void);
static int UnitsAlive(int *house);
static int UnitsKilled(int *house);

void DrawLiveStats()
{
    int *greyRemap = (void *)0x00666E8A; // the grey colour scheme (ColorRemaps[5])
    int xLeft = SideBarPanelLeftPosX - 16;
    int xRight = SideBarPanelLeftPosX + 143;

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

    for (int i = 0; i < HumanPlayers; i++)
    {
        int *house = HouseClass__As_Pointer(12 + i); // 12 = Multi1 aka the first multiplayer house
        int *isSpectator = (void *)house + HC_IS_SPECTATOR;
        if (*isSpectator) continue;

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

static int CountActivePlayers(void)
{
    int count = 0;
    for (int i = 0; i < HumanPlayers; i++)
    {
        int *house = HouseClass__As_Pointer(12 + i);
        int *isSpectator = (void *)house + HC_IS_SPECTATOR;
        if (!*isSpectator) count++;
    }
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
    if (!*typePointer) return 0; // tracker not allocated (e.g. no vessel tracker)
    int *arrayLength = (void *)*typePointer + 4;
    int *typeArray = UnitTrackerClass__Get_All_Totals((void *)*typePointer);
    int result = 0;
    for (int i = 0; i < *arrayLength; i++) result += typeArray[i];
    return result;
}

static int *GetPlayerRemapControlType(int *housePointer)
{
    uint8_t *color = (void *)housePointer + HC_PLAYER_COLOR;
    int *result = (void *)0x00666908 + (*color * 282);
    return result;
}
