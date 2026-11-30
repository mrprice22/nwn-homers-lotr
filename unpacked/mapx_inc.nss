// mapx_inc.nss - persistent map exploration + one-time exploration XP.
//
// Roadmap: persistant-map-exploration (player idea, Sync). Every server reset
// wiped each character's map fog. Now:
//
//   * The explored tiles of every area are remembered per CHARACTER and put
//     back on the next visit, reset or not.
//   * Explore MAPX_PCT_DONE (90) percent of an area's tiles and the area is
//     complete: the whole map is revealed, the character is paid
//     MapX_AreaXP() once, and every later visit reveals it in full.
//
// WHERE IT IS STORED: the character's own SQLite DB (SqlPrepareQueryObject on
// the PC), which the engine saves into the .bic - not a campaign DB. The claim
// row and the XP it paid are therefore saved together (a crash loses both or
// neither), the record follows the character through the prod->dev vault sync
// (which copies .bic files only), and writes cost no disk I/O until the
// character is saved. Table: mapx(area PK, state, done_at, xp); state is one
// '0'/'1' per tile, row-major (y * width + x), until the area is done.
//
// Restoring sets explored tiles only and never clears one, so restoring an old
// snapshot can never undo exploration the character did this session.
//
// WIRING: leash_to_area.nss (the OnEnter every area reaches, enforced by
// tests/check_area_enter_hook.py) runs mapx_enter for every entering PC.
// mapx_enter snapshots the area just left, restores this one and starts a
// 30-second per-PC scan loop. mod_clientexit snapshots the current area.
//
// Each completion is also recorded as a raw fact in statsdb.area_explored for
// the wiki's Explorer stat (admins included; the reader filters them).
//
// THE INCLUDE TRAP: this file is an include (and pulls in stats_db and
// loot_data_inc). After changing it, build with repack-homers-lotr-clean.

#include "loot_data_inc"
#include "stats_db"
#include "color"

const int   MAPX_PCT_DONE = 90;      // percent of tiles that completes an area
const float MAPX_TICK     = 30.0;    // seconds between scans while in an area
const int   MAPX_XP_MIN   = 500;     // level-1 areas and areas with no hostiles
const int   MAPX_XP_MAX   = 5000;    // loot level MAPX_LVL_MAX and above
const int   MAPX_LVL_MAX  = 55;      // highest area loot level in the module

// ---------------------------------------------------------------------------
// Area rules
// ---------------------------------------------------------------------------

// DM, admin and utility areas never track or pay. Set local int MAPX_SKIP = 1
// on an area (toolset Variables) to add one without a code change.
int MapX_IsSkipArea(object oArea)
{
    if (!GetIsObjectValid(oArea)) return TRUE;
    if (GetLocalInt(oArea, "MAPX_SKIP")) return TRUE;
    string r = GetResRef(oArea);
    return r == "dmcloningchamber" || r == "dmcontrolroom"
        || r == "dmeventarea"      || r == "dmhq"
        || r == "appearancechange" || r == "area017"
        || r == "prison";
}

// Percent of tiles needed to complete oArea. An area whose map can never be
// uncovered that far (large walled-off sections) can lower it with local int
// MAPX_PCT on the area.
int MapX_DonePct(object oArea)
{
    int n = GetLocalInt(oArea, "MAPX_PCT");
    return (n > 0 && n <= 100) ? n : MAPX_PCT_DONE;
}

// One-time reward for completing sArea, linear in the area's loot level
// (median hostile CR, bin/gen-area-loot-levels.py): level 1 = 500, level 55
// = 5000, rounded to 50. Areas with no level (towns, inns) pay the minimum.
int MapX_AreaXP(string sArea)
{
    int nLvl = LootD_AreaLevel(sArea);
    if (nLvl <= 1) return MAPX_XP_MIN;
    if (nLvl >= MAPX_LVL_MAX) return MAPX_XP_MAX;
    int nXP = MAPX_XP_MIN
            + (nLvl - 1) * (MAPX_XP_MAX - MAPX_XP_MIN) / (MAPX_LVL_MAX - 1);
    nXP = ((nXP + 25) / 50) * 50;
    if (nXP < MAPX_XP_MIN) nXP = MAPX_XP_MIN;
    if (nXP > MAPX_XP_MAX) nXP = MAPX_XP_MAX;
    return nXP;
}

// A real player character: not a DM, not a DM-possessed creature, not a
// possessed familiar.
int MapX_IsPlayer(object oPC)
{
    return GetIsObjectValid(oPC) && GetIsPC(oPC) && !GetIsDM(oPC)
        && !GetIsDMPossessed(oPC) && !GetIsPossessedFamiliar(oPC);
}

// ---------------------------------------------------------------------------
// Character DB
// ---------------------------------------------------------------------------

void MapX_InitPC(object oPC)
{
    if (GetLocalInt(oPC, "MAPX_INIT")) return;
    sqlquery q = SqlPrepareQueryObject(oPC,
        "CREATE TABLE IF NOT EXISTS mapx (" +
        "area TEXT PRIMARY KEY," +
        "state TEXT," +
        "done_at INTEGER," +
        "xp INTEGER)");
    SqlStep(q);
    SetLocalInt(oPC, "MAPX_INIT", 1);
}

// TRUE once sArea is complete for this character. Cached per area as local int
// MAPX_D_<area>: 1 = done, 2 = not done.
int MapX_IsDone(object oPC, string sArea)
{
    int c = GetLocalInt(oPC, "MAPX_D_" + sArea);
    if (c) return c == 1;
    MapX_InitPC(oPC);
    sqlquery q = SqlPrepareQueryObject(oPC,
        "SELECT 1 FROM mapx WHERE area = @a AND done_at IS NOT NULL");
    SqlBindString(q, "@a", sArea);
    int bDone = SqlStep(q);
    SetLocalInt(oPC, "MAPX_D_" + sArea, bDone ? 1 : 2);
    return bDone;
}

string MapX_LoadState(object oPC, string sArea)
{
    string s = GetLocalString(oPC, "MAPX_ST_" + sArea);
    if (s != "") return s;
    MapX_InitPC(oPC);
    sqlquery q = SqlPrepareQueryObject(oPC,
        "SELECT state FROM mapx WHERE area = @a");
    SqlBindString(q, "@a", sArea);
    if (SqlStep(q)) s = SqlGetString(q, 0);
    SetLocalString(oPC, "MAPX_ST_" + sArea, s);
    return s;
}

// Writes the snapshot only when it changed since the last write.
void MapX_StoreState(object oPC, string sArea, string sState)
{
    if (sState == GetLocalString(oPC, "MAPX_ST_" + sArea)) return;
    MapX_InitPC(oPC);
    sqlquery q = SqlPrepareQueryObject(oPC,
        "INSERT INTO mapx (area, state) VALUES (@a, @s) " +
        "ON CONFLICT(area) DO UPDATE SET state = excluded.state " +
        "WHERE mapx.done_at IS NULL");
    SqlBindString(q, "@a", sArea);
    SqlBindString(q, "@s", sState);
    SqlStep(q);
    SetLocalString(oPC, "MAPX_ST_" + sArea, sState);
}

// ---------------------------------------------------------------------------
// Completion
// ---------------------------------------------------------------------------

void MapX_RecordStat(object oPC, string sArea, int nXP)
{
    sqlquery q = SqlPrepareQueryCampaign(STATS_DB,
        "INSERT OR IGNORE INTO area_explored " +
        "(uuid, area, at, xp, cdkey, player, pc) VALUES " +
        "(@u, @a, CAST(strftime('%s','now') AS INTEGER), @x, @k, @p, @n)");
    SqlBindString(q, "@u", GetObjectUUID(oPC));
    SqlBindString(q, "@a", sArea);
    SqlBindInt(q, "@x", nXP);
    SqlBindString(q, "@k", GetPCPublicCDKey(oPC, TRUE));
    SqlBindString(q, "@p", GetPCPlayerName(oPC));
    SqlBindString(q, "@n", GetName(oPC));
    SqlStep(q);
}

void MapX_Complete(object oPC, object oArea)
{
    string sArea = GetResRef(oArea);
    if (MapX_IsDone(oPC, sArea)) return;
    int nXP = MapX_AreaXP(sArea);

    MapX_InitPC(oPC);
    sqlquery q = SqlPrepareQueryObject(oPC,
        "INSERT INTO mapx (area, state, done_at, xp) VALUES " +
        "(@a, NULL, CAST(strftime('%s','now') AS INTEGER), @x) " +
        "ON CONFLICT(area) DO UPDATE SET state = NULL, " +
        "done_at = excluded.done_at, xp = excluded.xp " +
        "WHERE mapx.done_at IS NULL");
    SqlBindString(q, "@a", sArea);
    SqlBindInt(q, "@x", nXP);
    SqlStep(q);
    SetLocalInt(oPC, "MAPX_D_" + sArea, 1);
    DeleteLocalString(oPC, "MAPX_ST_" + sArea);

    ExploreAreaForPlayer(oArea, oPC, TRUE);
    GiveXPToCreature(oPC, nXP);
    SendMessageToPC(oPC, COLOR_LIGHT_BLUE + "You have fully explored " +
        GetName(oArea) + ". Its map is yours to keep. (+" + IntToString(nXP) +
        " XP)" + COLOR_END);
    FloatingTextStringOnCreature("Area explored! +" + IntToString(nXP) + " XP",
        oPC, FALSE);
    MapX_RecordStat(oPC, sArea, nXP);
    WriteTimestampedLogEntry("[MapX] " + GetName(oPC) + " explored " + sArea +
        " (+" + IntToString(nXP) + " XP)");

    // Put the claim and the XP on disk together.
    ExportSingleCharacter(oPC);
}

// ---------------------------------------------------------------------------
// Scan / restore
// ---------------------------------------------------------------------------

// Reads oPC's explored tiles in oArea. Completes the area at MapX_DonePct,
// otherwise stores the snapshot. Returns TRUE when the area is complete.
int MapX_Scan(object oPC, object oArea)
{
    if (!MapX_IsPlayer(oPC) || MapX_IsSkipArea(oArea)) return TRUE;
    string sArea = GetResRef(oArea);
    if (MapX_IsDone(oPC, sArea)) return TRUE;

    int nW = GetAreaSize(AREA_WIDTH, oArea);
    int nH = GetAreaSize(AREA_HEIGHT, oArea);
    if (nW <= 0 || nH <= 0) return TRUE;

    string s = "";
    int nSeen = 0;
    int x, y;
    for (y = 0; y < nH; y++)
    {
        for (x = 0; x < nW; x++)
        {
            if (GetTileExplored(oPC, oArea, x, y) == 1)
            {
                s += "1";
                nSeen++;
            }
            else
                s += "0";
        }
    }

    if (nSeen * 100 >= MapX_DonePct(oArea) * nW * nH)
    {
        MapX_Complete(oPC, oArea);
        return TRUE;
    }
    MapX_StoreState(oPC, sArea, s);
    return FALSE;
}

// Puts the remembered map back: the whole map for a completed area, else
// every tile in the saved snapshot (adding only, never clearing).
void MapX_Restore(object oPC, object oArea)
{
    string sArea = GetResRef(oArea);
    if (MapX_IsDone(oPC, sArea))
    {
        ExploreAreaForPlayer(oArea, oPC, TRUE);
        return;
    }
    string s = MapX_LoadState(oPC, sArea);
    int nW = GetAreaSize(AREA_WIDTH, oArea);
    int nH = GetAreaSize(AREA_HEIGHT, oArea);
    if (s == "" || GetStringLength(s) != nW * nH) return;   // none, or resized

    int i, n = nW * nH;
    for (i = 0; i < n; i++)
    {
        if (GetSubString(s, i, 1) == "1")
            SetTileExplored(oPC, oArea, i % nW, i / nW, TRUE);
    }
}

// The per-PC scan loop. MAPX_GEN changes on every area entry, so a loop from
// an earlier area (or an earlier entry of this one) ends at its next tick.
void MapX_Tick(object oPC, object oArea, int nGen)
{
    if (!GetIsObjectValid(oPC)) return;
    if (GetLocalInt(oPC, "MAPX_GEN") != nGen) return;
    if (GetArea(oPC) != oArea) return;
    if (MapX_Scan(oPC, oArea)) return;
    DelayCommand(MAPX_TICK, MapX_Tick(oPC, oArea, nGen));
}
