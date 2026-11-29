// stats_boss_inc.nss - Season 3 boss kill log: statsdb.boss_kills.
//
// One row per PC-credited kill of a Roll-of-the-Fallen registry boss (roadmap:
// stat-boss-kill-log): who landed it, the whole party, when, and how long the
// fight took. The wiki reader in GIT/nwn_manager (bin/nwn_wiki/players/
// bosskills.py) turns the rows into each boss page's "Fastest kill" line and
// the Hall of Fame's boss-kill standings.
//
// WHO IS IN THE PARTY: exactly the bestiary's definition, on purpose, so the
// wiki's boss figures can never disagree with the Solo/Party bestiary counts.
// That is the bst_ctrb_N contributor list bst_ondamage gathers on the boss
// (every distinct non-DM PC that damaged it, summons and henchmen credited to
// their master) with the killing blow's owning PC folded in by bst_ondeath.
// Solo = one contributor. A contributor need not be in the area at the kill.
//
// WHICH CREATURES: only bosses on the Roll-of-the-Fallen registry
// (respawndb.boss_registry, seeded from brd_db.nss's generated block). The test
// is enr_inc's ENR_IsRegistryBoss: one campaign-DB lookup per creature life,
// cached on the creature as enr_isboss, which the enrage system has already
// paid for any boss a PC has hit. Everything else costs one local read.
//
// THE FIGHT CLOCK. fight_s = death time - the start of the CURRENT fight. The
// start is stamped (a local int, no DB write) by bst_ondamage on the first PC
// damage of a fight, which is detected with enr_inc's own per-fight marker:
// enr_snap is set by ENR_OnBossDamaged on the first PC damage of a life and
// deleted by ENR_DoReset when an abandoned boss resets (full heal, kit restored,
// sent home). So a boss that resets restarts its clock at the next hit, and the
// reset is counted in `resets` - a reset fight is a new fight, not a slow one.
// A boss that is merely LEASHED home (leash_to_area) keeps its wounds and keeps
// its clock: the fight never stopped. A boss that dies with no stamp (killed by
// its very first hit, before any OnDamaged ran) logs started_at/fight_s NULL -
// unverifiable, so the reader never lets it set a record.
//
// RAW FACTS, NOT VERDICTS (CLAUDE-stats.md). Admin characters are recorded;
// the reader drops them against admindb. is_dm marks a killing blow landed by a
// DM (or a DM's summon) - DMs are never contributors, so it is the one way a DM
// shows up in a row at all.
//
// Its own include so stats_db.nss (included by onmoduleload) never has to
// change for a new collector: StatsBoss_InitDb() is called from onmoduleload,
// StatsBoss_StartFight() from bst_ondamage and StatsBoss_Record() from
// bst_ondeath - all three gained an #include line, so nasher rebuilds them.

#include "stats_db"
#include "enr_inc"
#include "nwnx_util"

// Idempotent - called once from onmoduleload.nss, never on the login frame.
void StatsBoss_InitDb()
{
    // at / started_at = unix seconds. resref = the registry (canonical) resref,
    // boss_resref = the blueprint that actually died (a variant aliases to its
    // canonical, e.g. the leveled Xanith blueprints). area = the area resref of
    // the corpse. killer_* = the killing blow's owning PC, else the first
    // contributor. party_uuids / party_cdkeys / party_names = JSON arrays in the
    // same order, killer included. fight_s = at - started_at, NULL when the
    // fight was never stamped. resets = how many times the boss reset (and so
    // restarted its clock) during this life before it died.
    sqlquery q = SqlPrepareQueryCampaign(STATS_DB,
        "CREATE TABLE IF NOT EXISTS boss_kills (" +
        "id INTEGER PRIMARY KEY AUTOINCREMENT," +
        "at INTEGER NOT NULL," +
        "resref TEXT NOT NULL," +
        "boss_resref TEXT," +
        "boss_name TEXT," +
        "area TEXT," +
        "killer_uuid TEXT," +
        "killer_cdkey TEXT," +
        "killer_player TEXT," +
        "killer_name TEXT," +
        "is_dm INTEGER NOT NULL DEFAULT 0," +
        "party_n INTEGER NOT NULL," +
        "solo INTEGER NOT NULL," +
        "party_uuids TEXT," +
        "party_cdkeys TEXT," +
        "party_names TEXT," +
        "started_at INTEGER," +
        "fight_s INTEGER," +
        "resets INTEGER NOT NULL DEFAULT 0)");
    SqlStep(q);
    q = SqlPrepareQueryCampaign(STATS_DB,
        "CREATE INDEX IF NOT EXISTS boss_kills_resref ON boss_kills(resref, at)");
    SqlStep(q);
}

// From bst_ondamage, on PC-attributed damage, BEFORE ENR_OnBossDamaged runs.
// Stamps the fight start when this hit opens a fight: the first PC damage of
// the boss's life, or the first after an ENR_DoReset. Locals only.
void StatsBoss_NoteDamage(object oBoss)
{
    // enr_snap set = a fight is already running (see the header).
    if (GetLocalInt(oBoss, "enr_snap")) return;
    if (GetIsDead(oBoss)) return;
    if (!ENR_IsRegistryBoss(oBoss)) return;

    // A stamp from an earlier fight in this same life means the boss reset.
    if (GetLocalInt(oBoss, "sbk_t0") != 0)
        SetLocalInt(oBoss, "sbk_resets", GetLocalInt(oBoss, "sbk_resets") + 1);
    SetLocalInt(oBoss, "sbk_t0", NWNX_Util_GetHighResTimeStamp().seconds);
}

// From bst_ondeath, once the bestiary has folded the killing blow into the
// bst_ctrb_N contributor list. oKiller = the killing blow's owning non-DM PC
// (OBJECT_INVALID when none); bDmBlow = the killing blow came from a DM. One
// INSERT per boss kill; no-op for anything not on the registry or with no PC
// contributor (the bestiary does not count those either).
void StatsBoss_Record(object oBoss, object oKiller, int bDmBlow)
{
    if (!ENR_IsRegistryBoss(oBoss)) return;

    json jU = JsonArray();
    json jK = JsonArray();
    json jN = JsonArray();
    object oFirst = OBJECT_INVALID;
    int nParty = 0;
    int nN = GetLocalInt(oBoss, "bst_ctrb_n");
    int i;
    for (i = 0; i < nN; i++)
    {
        object m = GetLocalObject(oBoss, "bst_ctrb_" + IntToString(i));
        if (!GetIsObjectValid(m) || !GetIsPC(m) || GetIsDM(m)) continue;
        if (!GetIsObjectValid(oFirst)) oFirst = m;
        jU = JsonArrayInsert(jU, JsonString(GetObjectUUID(m)));
        jK = JsonArrayInsert(jK, JsonString(GetPCPublicCDKey(m)));
        jN = JsonArrayInsert(jN, JsonString(GetName(m)));
        nParty++;
    }
    if (nParty == 0) return;
    if (!GetIsObjectValid(oKiller)) oKiller = oFirst;

    int nT0 = GetLocalInt(oBoss, "sbk_t0");

    sqlquery q = SqlPrepareQueryCampaign(STATS_DB,
        "INSERT INTO boss_kills (at, resref, boss_resref, boss_name, area," +
        " killer_uuid, killer_cdkey, killer_player, killer_name, is_dm," +
        " party_n, solo, party_uuids, party_cdkeys, party_names," +
        " started_at, fight_s, resets) VALUES (" +
        "CAST(strftime('%s','now') AS INTEGER), @r, @br, @bn, @ar," +
        " @ku, @kk, @kp, @kn, @dm, @pn, @so, @pu, @pk, @pnm," +
        " NULLIF(@t0, 0)," +
        " CASE WHEN @t0 > 0 THEN CAST(strftime('%s','now') AS INTEGER) - @t0" +
        " ELSE NULL END, @rs)");
    SqlBindString(q, "@r",  BRD_Canonical(GetResRef(oBoss)));
    SqlBindString(q, "@br", GetResRef(oBoss));
    SqlBindString(q, "@bn", GetName(oBoss));
    SqlBindString(q, "@ar", GetResRef(GetArea(oBoss)));
    SqlBindString(q, "@ku", GetObjectUUID(oKiller));
    SqlBindString(q, "@kk", GetPCPublicCDKey(oKiller));
    SqlBindString(q, "@kp", GetPCPlayerName(oKiller));
    SqlBindString(q, "@kn", GetName(oKiller));
    SqlBindInt   (q, "@dm", bDmBlow);
    SqlBindInt   (q, "@pn", nParty);
    SqlBindInt   (q, "@so", nParty == 1);
    SqlBindString(q, "@pu", JsonDump(jU));
    SqlBindString(q, "@pk", JsonDump(jK));
    SqlBindString(q, "@pnm", JsonDump(jN));
    SqlBindInt   (q, "@t0", nT0);
    SqlBindInt   (q, "@rs", GetLocalInt(oBoss, "sbk_resets"));
    SqlStep(q);
}
