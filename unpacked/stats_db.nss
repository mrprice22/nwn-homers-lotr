// stats_db.nss - the per-season "statsdb" campaign DB: Season 3 wiki collectors.
//
// One DB for every Season 3 collector (roadmap epic season3-launch). Each
// collector adds its tables to Stats_InitDb() below and keeps its writer in its
// own script or include, so this file stays DDL + the DB name only. The rules
// every collector follows are in CLAUDE-stats.md; the short form:
//
//   * PER SEASON. statsdb lives in this season's own database/ dir and is never
//     shared or symlinked (bin/season-shared-dbs.sh moves meritdb + admindb
//     only). A new season starts with an empty one, which is the point.
//   * DDL HERE, called once from onmoduleload.nss - never from client enter
//     (28 synchronous commits per login were felt as server lag).
//   * No reserved table names: the engine owns meta, db and migrations in every
//     campaign DB and refuses script statements against them (SQLITE_AUTH 23).
//   * No per-hit writes: one row per deliberate player action or per event that
//     matters (a boss kill), everything high-frequency as a per-day upsert.
//   * RAW FACTS, NOT VERDICTS. Record who/what/when and let the wiki reader
//     (GIT/nwn_manager, bin/nwn_wiki) apply every threshold, window and
//     exclusion. Admin characters ARE recorded; the reader drops them against
//     admindb.admins. A rule change then costs a wiki rebuild, not a repack.
//
// THE INCLUDE TRAP: this file is an include. Adding a CREATE TABLE here changes
// what onmoduleload.ncs must contain, and nasher does not reliably recompile a
// script whose include changed - build with repack-homers-lotr-clean and check
// `strings onmoduleload.ncs | grep <new table>` (CLAUDE.md, "Editing a .nss
// include").

const string STATS_DB = "statsdb";

// Idempotent - safe to call on every module load.
void Stats_InitDb()
{
    // --- Donations Chest (roadmap: wiki-chest-stats; writer don_chest_dist) ---
    // One row per player deposit/withdrawal. at = unix seconds. unit_value is
    // the forge's true value of ONE unit (ForgeItemValue(oItem, TRUE)), -1 when
    // it could not be valued; the reader multiplies by stack, so a 99-stack of
    // costly ammo can never overflow a 32-bit int here. stock = how the item
    // first entered the chest when a script put it there: "cheat" (dev/test
    // best-in-slot restock) or "seed" (the per-reset donations loot); "" for
    // anything else. item_uuid is GetObjectUUID - "" when the item had already
    // merged into another stack and no longer existed when the event ran.
    sqlquery q = SqlPrepareQueryCampaign(STATS_DB,
        "CREATE TABLE IF NOT EXISTS chest_events (" +
        "id INTEGER PRIMARY KEY AUTOINCREMENT," +
        "at INTEGER NOT NULL," +
        "cdkey TEXT NOT NULL," +
        "player TEXT," +
        "uuid TEXT," +
        "pc TEXT," +
        "is_dm INTEGER NOT NULL DEFAULT 0," +
        "action TEXT NOT NULL," +
        "item_uuid TEXT," +
        "resref TEXT," +
        "tag TEXT," +
        "name TEXT," +
        "stack INTEGER," +
        "unit_value INTEGER," +
        "stock TEXT)");
    SqlStep(q);
    q = SqlPrepareQueryCampaign(STATS_DB,
        "CREATE INDEX IF NOT EXISTS chest_events_item ON chest_events(item_uuid)");
    SqlStep(q);

    // --- Map exploration (roadmap: persistant-map-exploration; writer
    // mapx_inc MapX_RecordStat) ---
    // One row per character per area the first time it is fully explored
    // (90% of tiles). at = unix seconds; xp = the one-time reward paid. The
    // gameplay record lives in the character's own DB; this is the wiki's
    // Explorer ranking source.
    q = SqlPrepareQueryCampaign(STATS_DB,
        "CREATE TABLE IF NOT EXISTS area_explored (" +
        "uuid TEXT NOT NULL," +
        "area TEXT NOT NULL," +
        "at INTEGER NOT NULL," +
        "xp INTEGER," +
        "cdkey TEXT," +
        "player TEXT," +
        "pc TEXT," +
        "PRIMARY KEY (uuid, area))");
    SqlStep(q);
}
