#include <windows.h>
#include <stdint.h>
#include "houseclass.h"

// Spectator / replay live stats, drawn inside SidebarClass::Draw_It (hook in
// src/spectator.asm). Called with all registers saved, once per sidebar redraw.
//
// One RA2-style card per player: a box with a border and text in the player's own
// colour. Defeated players are drawn in grey.
//
//   +--------------------------------+
//   | SoulTaker              8717 $  |
//   | 0 Enemies Killed               |
//   | V 2 I 1 S 0 A 2                |
//   | B 3 (-1)                       |
//   +--------------------------------+
//
// Unit breakdown = vehicles, infantry, vessels and aircraft currently on the map
// Buildings      = structures standing, with destroyed buildings in parentheses
// Enemies Killed = units and buildings destroyed so far
// Money          = Credits + Tiberium, the sum the engine uses in
//                  HouseClass::Available_Money (EA source: HOUSE.CPP)
//
// When the 4-row cards no longer fit between the radar buttons and the strip arrows
// (more than 4 players at 640x400; the check uses the real screen height), each card
// becomes 2 rows: name + money, then "K <killed>  U <units>  B <buildings>".
//
// This file only touches fixed retail RA95 addresses (house table, sidebar strip
// position, Fancy_Text_Print, HidPage) and no patch-defined variables such as
// HumanPlayers or SideBarPanelLeftPosX. That lets the very same code link into the
// full Makefile build AND into the additive replay build
// (tools/replay/build_test_binary.py), which patches the shipped package exe whose
// own DrawLiveStats is the old panel.

#define STATS_ADDR_HOUSE_COUNT  0x0065D9A0u // number of entries in the house table
#define STATS_ADDR_HOUSE_PTRS   0x0065D9C8u // pointer to the table of HouseClass pointers
#define STATS_ADDR_SIDEBAR_X    0x0066929Fu // Map + 0x104F: left sidebar strip X (== SideBarPanelLeftPosX)
#define STATS_ADDR_FANCY_PRINT  0x004AE8C0u // Fancy_Text_Print (cdecl)
#define STATS_ADDR_LOGICPAGE    0x006AC274u // GraphicViewPortClass *LogicPage
#define STATS_ADDR_HIDPAGE      0x006807CCu // GraphicViewPortClass HidPage
#define STATS_FIRST_MULTI_HOUSE 12          // Multi1, the first multiplayer house
#define STATS_MAX_CARDS         8

typedef void (*FancyTextPrintFn)(const char *format, unsigned x, unsigned y, int *remap,
                                 unsigned backColor, int printType, ...);
#define Fancy_Text_Print ((FancyTextPrintFn)STATS_ADDR_FANCY_PRINT)

// Provided by src/replay-controls-hooks.asm (present in both builds).
int pb_watcom_hidpage_lock(void);
void pb_watcom_hidpage_unlock(void);

typedef struct
{
    uint8_t *offset;
    int width;
    int height;
    int x_add;
    int y_add;
    int unk14;
    int pitch;
} StatsViewPort;

// Layout, all in screen pixels. The card area is the empty sidebar strip region:
// below the radar button row and above the strip scroll arrows.
#define CARD_TOP_Y          180
#define CARD_BOTTOM_MARGIN  32      // keep clear of the scroll arrows at the bottom
#define CARD_LEFT_INSET     14      // card left edge  = sidebarX - 14
#define CARD_RIGHT_INSET    139     // card right edge = sidebarX + 139
#define CARD_TEXT_PAD       5       // text inset inside the left/right border
#define CARD_TEXT_TOP       1       // card top -> origin of the first text row (glyphs start ~3px lower)
#define CARD_EXTRA_HEIGHT   5       // card height = rows * pitch + this
#define CARD_GAP            2       // space between cards
#define ROW_PITCH           10      // distance between text rows
#define ROW_PITCH_MIN       8

#define PRINT_LEFT          0x4046  // TPF_USE_GRAD_PAL | TPF_FULLSHADOW | TPF_6PT_GRAD
#define PRINT_RIGHT         0x4216  // TPF_USE_GRAD_PAL | TPF_RIGHT | TPF_NOSHADOW | TPF_6PT_GRAD

#define BACK_COLOR          0x0C    // card fill: the "black" the original panel and sidebar use
#define TEXT_BACK           0       // text background: transparent, so a row never erases the one above
#define DEAD_FLAG           0x01    // HC_FLAGS2 bit 0 (HC_Defeated)

static int *Stats_GetHouse(int slot);
static int *Stats_GetPlayerRemap(int *house);
static int Stats_GetTotals(int *typePointer);
static int Stats_UnitsKilled(int *house);
static int Stats_Fits(int players, int rows, int pitch, int available);
static void Stats_FillRect(StatsViewPort *vp, int x, int y, int w, int h, uint8_t color);
static void Stats_DrawCardBox(StatsViewPort *vp, int x, int y, int w, int h, uint8_t border);

void DrawLiveStats()
{
    int *greyRemap = (void *)0x00666E8A; // the grey colour scheme (ColorRemaps[5])
    int sidebarX = *(volatile int *)STATS_ADDR_SIDEBAR_X;
    int cardX = sidebarX - CARD_LEFT_INSET;
    int cardW = (sidebarX + CARD_RIGHT_INSET) - cardX + 1;
    int textLeft = cardX + CARD_TEXT_PAD;
    int textRight = cardX + cardW - CARD_TEXT_PAD;

    // Gather the players that get a card.
    int *houses[STATS_MAX_CARDS];
    int players = 0;
    for (int slot = 0; slot < STATS_MAX_CARDS; slot++)
    {
        int *house = Stats_GetHouse(slot);
        if (house) houses[players++] = house;
    }
    if (players == 0) return;

    StatsViewPort *vp = (StatsViewPort *)STATS_ADDR_HIDPAGE;
    int screenHeight = vp->height > 0 ? vp->height : 400;
    int available = screenHeight - CARD_BOTTOM_MARGIN - CARD_TOP_Y;

    // Full cards (4 rows) whenever they fit; this depends on the screen height, so a
    // 640x400 game switches to 2-row cards at 5 players while 1920x1080 never has to.
    int compact = 0;
    int rows = 4;
    int pitch = ROW_PITCH;
    if (!Stats_Fits(players, rows, pitch, available))
    {
        compact = 1;
        rows = 2;
        while (pitch > ROW_PITCH_MIN && !Stats_Fits(players, rows, pitch, available))
            pitch--;
    }
    int cardH = rows * pitch + CARD_EXTRA_HEIGHT;

    // Pass 1: card backgrounds and borders. Redrawing the whole card every time also
    // clears the previous numbers, so shorter text never leaves remnants behind.
    // Only possible while the game renders to HidPage (it does inside Draw_It).
    if (*(volatile uint32_t *)STATS_ADDR_LOGICPAGE == STATS_ADDR_HIDPAGE && pb_watcom_hidpage_lock())
    {
        int y = CARD_TOP_Y;
        for (int i = 0; i < players; i++)
        {
            uint8_t flags = *((uint8_t *)houses[i] + HC_FLAGS2);
            int *remap = (flags & DEAD_FLAG) ? greyRemap : Stats_GetPlayerRemap(houses[i]);
            Stats_FillRect(vp, cardX, y, cardW, cardH, BACK_COLOR);
            Stats_DrawCardBox(vp, cardX, y, cardW, cardH, *((uint8_t *)remap + 1) /* RemapControlType.Color */);
            y += cardH + CARD_GAP;
        }
        pb_watcom_hidpage_unlock();
    }

    // Pass 2: text.
    int y = CARD_TOP_Y + CARD_TEXT_TOP;
    for (int i = 0; i < players; i++)
    {
        int *house = houses[i];
        uint8_t flags = *((uint8_t *)house + HC_FLAGS2);
        int *remap = (flags & DEAD_FLAG) ? greyRemap : Stats_GetPlayerRemap(house);

        char *playerName = (void *)house + HC_PLAYER_NAME;
        int money = *(int *)((void *)house + HC_Credits) + *(int *)((void *)house + HC_Tiberium);
        int vehicles = *(int *)((void *)house + HC_CurrentUnitCount);
        int infantry = *(int *)((void *)house + HC_CurrentInfantryCount);
        int vessels = *(int *)((void *)house + HC_CurrentVesselCount);
        int aircraft = *(int *)((void *)house + HC_CurrentAircraftCount);
        int buildings = *(int *)((void *)house + HC_CurrentBuildingCount);
        int buildingsKilled = Stats_GetTotals((void *)house + HC_BUILDINGS_KILLED);
        int killed = Stats_UnitsKilled(house);

        Fancy_Text_Print(playerName, textLeft, y, remap, TEXT_BACK, PRINT_LEFT);
        Fancy_Text_Print("%d $", textRight, y, remap, TEXT_BACK, PRINT_RIGHT, money);

        if (compact)
        {
            // The font is ~7.7px per character, so the words don't fit on one line.
            Fancy_Text_Print("K%d V%d I%d S%d A%d", textLeft, y + pitch, remap, TEXT_BACK, PRINT_LEFT,
                             killed, vehicles, infantry, vessels, aircraft);
        }
        else
        {
            Fancy_Text_Print("%d Enemies Killed", textLeft, y + pitch, remap, TEXT_BACK, PRINT_LEFT, killed);
            Fancy_Text_Print("V %d I %d S %d A %d", textLeft, y + pitch * 2, remap, TEXT_BACK, PRINT_LEFT,
                             vehicles, infantry, vessels, aircraft);
            Fancy_Text_Print("B %d (-%d)", textLeft, y + pitch * 3, remap, TEXT_BACK, PRINT_LEFT,
                             buildings, buildingsKilled);
        }

        y += cardH + CARD_GAP;
    }
}

static int Stats_Fits(int players, int rows, int pitch, int available)
{
    int cardH = rows * pitch + CARD_EXTRA_HEIGHT;
    return players * cardH + (players - 1) * CARD_GAP <= available;
}

// The house shown on card slot 0..7 (Multi1..Multi8), or NULL if that slot has no
// real player: not in the table, not active, not human, or a spectator.
static int *Stats_GetHouse(int slot)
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

// Units this house has destroyed: vehicles + infantry + vessels + aircraft.
static int Stats_UnitsKilled(int *house)
{
    return Stats_GetTotals((void *)house + HC_UNITS_KILLED)
         + Stats_GetTotals((void *)house + HC_INFANTRY_KILLED)
         + Stats_GetTotals((void *)house + HC_VESSELS_KILLED)
         + Stats_GetTotals((void *)house + HC_PLANES_KILLED)
         + Stats_GetTotals((void *)house + HC_BUILDINGS_KILLED);
}

static int Stats_GetTotals(int *typePointer)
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

static int *Stats_GetPlayerRemap(int *house)
{
    uint8_t color = *((uint8_t *)house + HC_PLAYER_COLOR);
    return (int *)(0x00666908 + color * 282);
}

static void Stats_FillRect(StatsViewPort *vp, int x, int y, int w, int h, uint8_t color)
{
    int stride = vp->width + vp->x_add + vp->pitch;
    int x0 = x < 0 ? 0 : x;
    int y0 = y < 0 ? 0 : y;
    int x1 = (x + w) > vp->width ? vp->width : (x + w);
    int y1 = (y + h) > vp->height ? vp->height : (y + h);
    if (!vp->offset || x0 >= x1 || y0 >= y1) return;

    for (int yy = y0; yy < y1; yy++)
    {
        uint8_t *row = vp->offset + yy * stride;
        for (int xx = x0; xx < x1; xx++) row[xx] = color;
    }
}

static void Stats_DrawCardBox(StatsViewPort *vp, int x, int y, int w, int h, uint8_t border)
{
    Stats_FillRect(vp, x, y, w, 1, border);
    Stats_FillRect(vp, x, y + h - 1, w, 1, border);
    Stats_FillRect(vp, x, y, 1, h, border);
    Stats_FillRect(vp, x + w - 1, y, 1, h, border);
}
