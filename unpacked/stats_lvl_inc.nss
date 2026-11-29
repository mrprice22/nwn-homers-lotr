// stats_lvl_inc.nss - Season 3 level-up log: statsdb.levelups.
//
// One row per completed character level-up, levels 2-60 alike (roadmap:
// stat-levelup-log). Levels 41-60 are ordinary engine levels since the HGLL
// leveler was retired, so the module's OnPlayerLevelUp (mod_level.nss) sees
// every one of them and is the only writer. The wiki reader in GIT/nwn_manager
// (bin/nwn_wiki/players/levels.py) turns the rows into the Hall of Fame's
// "First to 40" / "First to 60" awards.
//
// RAW EVENTS, NOT VERDICTS (CLAUDE-stats.md). A character that loses a level to
// death XP loss and levels again logs that level a second time - on purpose.
// The reader takes the FIRST time each character reached each level, so a
// relevel can never move anyone's date and nothing here needs to dedupe. Admin
// and DM characters are recorded too; the reader drops them against admindb.
//
// Its own include so stats_db.nss (included by onmoduleload) never has to
// change for a new collector: StatsLvl_InitDb() is called from onmoduleload,
// StatsLvl_Record() from mod_level.

#include "stats_db"

// Idempotent - called once from onmoduleload.nss, never on the login frame.
void StatsLvl_InitDb()
{
    // at = unix seconds. level = the character's total level AFTER the
    // level-up (GetHitDice). class = the class taken at that level
    // (NWNX_Creature_GetClassByLevel, a classes.2da row; whatever NWNX
    // returns is stored as-is, the reader treats it as informational only). xp = the
    // character's XP at the moment of the level-up. uuid = GetObjectUUID of the
    // character, the same key the bestiary uses.
    sqlquery q = SqlPrepareQueryCampaign(STATS_DB,
        "CREATE TABLE IF NOT EXISTS levelups (" +
        "id INTEGER PRIMARY KEY AUTOINCREMENT," +
        "at INTEGER NOT NULL," +
        "cdkey TEXT NOT NULL," +
        "player TEXT," +
        "uuid TEXT NOT NULL," +
        "char_name TEXT," +
        "is_dm INTEGER NOT NULL DEFAULT 0," +
        "level INTEGER NOT NULL," +
        "class INTEGER," +
        "xp INTEGER)");
    SqlStep(q);
    q = SqlPrepareQueryCampaign(STATS_DB,
        "CREATE INDEX IF NOT EXISTS levelups_uuid ON levelups(uuid, level)");
    SqlStep(q);
}

// One INSERT per level-up - a deliberate player action, never per tick.
void StatsLvl_Record(object oPC, int nLevel, int nClass)
{
    if (!GetIsObjectValid(oPC) || nLevel < 1) return;

    sqlquery q = SqlPrepareQueryCampaign(STATS_DB,
        "INSERT INTO levelups (at, cdkey, player, uuid, char_name, is_dm," +
        " level, class, xp) VALUES (" +
        "CAST(strftime('%s','now') AS INTEGER), @ck, @pl, @u, @n, @dm," +
        " @lv, @cl, @xp)");
    SqlBindString(q, "@ck", GetPCPublicCDKey(oPC));
    SqlBindString(q, "@pl", GetPCPlayerName(oPC));
    SqlBindString(q, "@u", GetObjectUUID(oPC));
    SqlBindString(q, "@n", GetName(oPC));
    SqlBindInt(q, "@dm", GetIsDM(oPC));
    SqlBindInt(q, "@lv", nLevel);
    SqlBindInt(q, "@cl", nClass);
    SqlBindInt(q, "@xp", GetXP(oPC));
    SqlStep(q);
}
