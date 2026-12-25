// codes_inc.nss
// The redemption-code table, and everything that reads it without granting a
// reward. Included by:
//   code_redeem.nss    the Code:<name> chat handler (it keeps ApplyCodeBenefit)
//   npg_codes_any.nss  the New Player's Guide "Any codes for me?" list
//
// To add a code:
//   1. Add a case to Codes_Def() below and bump CODES_COUNT.
//   2. Add its reward to ApplyCodeBenefit() in code_redeem.nss.
// Names are matched case-insensitively; `name` is the spelling players see.
// `announce` = FALSE keeps a code off the guide's list (make-good codes handed to
// the few players they were for). `desc` finishes "Code:<name> gives you ...".
// bin/list-promo-codes.py parses the case blocks, so keep their one-field-per-
// statement shape.
//
// INCLUDE TRAP: this file is #included. After editing it, a plain repack may
// reuse stale .ncs for code_redeem / npg_codes_any (see CLAUDE.md "Editing a
// .nss include"): build with repack-homers-lotr-clean, or verify with strings.

const string CODE_DB     = "coderedeem";
const int    CODES_COUNT = 13;

struct CodeDef
{
    string name;      // display spelling, e.g. "ThirdAgeDawns"
    string expiry;    // last valid day, "YYYY-MM-DD"
    int    announce;  // listed by the New Player's Guide while active
    string desc;      // what it gives, plain words
};

struct CodeDef Codes_Def(int i)
{
    struct CodeDef d;
    switch (i)
    {
        case 0: d.name = "FreeLegendary"; d.expiry = "2026-07-01"; d.announce = TRUE;
                d.desc = "a character at level 60"; break;
        case 1: d.name = "Defect20260516"; d.expiry = "2026-05-25"; d.announce = FALSE;
                d.desc = "25,000 XP"; break;
        case 2: d.name = "First100Hours"; d.expiry = "2026-07-01"; d.announce = TRUE;
                d.desc = "the Rod of the First 100 Hours"; break;
        case 3: d.name = "ForgingAhead"; d.expiry = "2026-07-15"; d.announce = TRUE;
                d.desc = "three Forgekeys"; break;
        case 4: d.name = "AmuletGift"; d.expiry = "2099-12-31"; d.announce = TRUE;
                d.desc = "a starter amulet"; break;
        case 5: d.name = "SlotToken"; d.expiry = "2026-08-06"; d.announce = TRUE;
                d.desc = "a slot token"; break;
        case 6: d.name = "GottaHaveMoreAmmo"; d.expiry = "2026-08-08"; d.announce = TRUE;
                d.desc = "an ammo replicator"; break;
        // Season 3 launch (go-live 2026-12-01, all expire 30 days later).
        // Roadmap: s3-launch-promo-codes.
        case 7: d.name = "ThirdAgeDawns"; d.expiry = "2026-12-31"; d.announce = TRUE;
                d.desc = "a Shard of Fate"; break;
        case 8: d.name = "ForgeAnew"; d.expiry = "2026-12-31"; d.announce = TRUE;
                d.desc = "three Forgekeys"; break;
        case 9: d.name = "SecondBreakfast"; d.expiry = "2026-12-31"; d.announce = TRUE;
                d.desc = "25,000 XP"; break;
        case 10: d.name = "ThirdAgeFounder"; d.expiry = "2026-12-31"; d.announce = TRUE;
                 d.desc = "the Rod of the Third Age"; break;
        case 11: d.name = "NewToMiddleEarth"; d.expiry = "2026-12-31"; d.announce = TRUE;
                 d.desc = "three pieces of level-40 random loot"; break;
        // Make-good for rolled loot that lost its elemental immunity before the
        // 2026-12-04 fix (roadmap: lo-imm-affix-dropped). One week only.
        case 12: d.name = "FateMended"; d.expiry = "2026-12-11"; d.announce = FALSE;
                 d.desc = "two Shards of Fate"; break;
    }
    return d;
}

// Returns the expiration date "YYYY-MM-DD" for sCodeLower, or "" if unknown.
string Codes_Expiration(string sCodeLower)
{
    int i;
    for (i = 0; i < CODES_COUNT; i++)
    {
        struct CodeDef d = Codes_Def(i);
        if (GetStringLowerCase(d.name) == sCodeLower) return d.expiry;
    }
    return "";
}

void Codes_EnsureSchema()
{
    sqlquery q = SqlPrepareQueryCampaign(CODE_DB,
        "CREATE TABLE IF NOT EXISTS redemptions (" +
        " code TEXT NOT NULL," +
        " cdkey TEXT NOT NULL," +
        " redeemed_at TEXT NOT NULL DEFAULT (datetime('now'))," +
        " PRIMARY KEY (code, cdkey))");
    SqlStep(q);

    // Accounts first seen in an earlier season before the seeder's cutoff
    // (2026-11-22, so late-S2 arrivals still count as new): kind 'name' = lowercased login
    // name, kind 'cdkey' = uppercased public CD key. Seeded out of band by
    // bin/seed-code-veterans.py (re-run it after the go-live DB wipe).
    q = SqlPrepareQueryCampaign(CODE_DB,
        "CREATE TABLE IF NOT EXISTS veterans (" +
        " kind TEXT NOT NULL," +
        " value TEXT NOT NULL," +
        " PRIMARY KEY (kind, value))");
    SqlStep(q);
}

// "YYYY-MM-DD" -> YYYYMMDD as an int, so dates can be compared (NWScript has
// no < or > on strings).
int Codes_DateKey(string sDate)
{
    return StringToInt(GetSubString(sDate, 0, 4) + GetSubString(sDate, 5, 2) +
                       GetSubString(sDate, 8, 2));
}

// Today's date as "YYYY-MM-DD" (UTC, the same clock the expiry check has
// always used).
string Codes_Today()
{
    sqlquery q = SqlPrepareQueryCampaign(CODE_DB, "SELECT date('now')");
    if (SqlStep(q)) return SqlGetString(q, 0);
    return "";
}

int Codes_IsExpired(string sExpDate)
{
    string sToday = Codes_Today();
    if (sToday == "") return FALSE;
    return Codes_DateKey(sToday) > Codes_DateKey(sExpDate);
}

int Codes_HasRedeemed(string sCodeLower, string sCDKey)
{
    sqlquery q = SqlPrepareQueryCampaign(CODE_DB,
        "SELECT 1 FROM redemptions WHERE code = @code AND cdkey = @cdkey");
    SqlBindString(q, "@code", sCodeLower);
    SqlBindString(q, "@cdkey", sCDKey);
    return SqlStep(q);
}

// Returns "" when oPC may redeem sCodeLower, otherwise the message to show.
// Checked before the benefit is applied, so a refusal is never recorded.
string Codes_Refusal(string sCodeLower, object oPC)
{
    if (sCodeLower != "newtomiddleearth") return "";

    // Fail closed: an unseeded table must never make everyone look new.
    sqlquery q = SqlPrepareQueryCampaign(CODE_DB, "SELECT COUNT(*) FROM veterans");
    if (!SqlStep(q) || SqlGetInt(q, 0) == 0)
        return "That code isn't available yet.";

    q = SqlPrepareQueryCampaign(CODE_DB,
        "SELECT 1 FROM veterans WHERE (kind = 'name' AND value = @name)" +
        " OR (kind = 'cdkey' AND value = @cdkey)");
    SqlBindString(q, "@name", GetStringLowerCase(GetPCPlayerName(oPC)));
    SqlBindString(q, "@cdkey", GetStringUpperCase(GetPCPublicCDKey(oPC)));
    if (SqlStep(q))
        return "That code is for travellers new to Middle-earth. Welcome back!";
    return "";
}

// One line per code oPC can still redeem: announced, not expired, not yet
// redeemed on this CD key, and not refused (the NewToMiddleEarth veterans
// rule). Lines are joined with "\n"; "" when there is nothing to offer.
string Codes_ListFor(object oPC)
{
    Codes_EnsureSchema();
    int nToday = Codes_DateKey(Codes_Today());
    string sCDKey = GetPCPublicCDKey(oPC);
    string sList = "";
    int i;
    for (i = 0; i < CODES_COUNT; i++)
    {
        struct CodeDef d = Codes_Def(i);
        if (!d.announce) continue;
        if (nToday > 0 && nToday > Codes_DateKey(d.expiry)) continue;
        string sLower = GetStringLowerCase(d.name);
        if (Codes_HasRedeemed(sLower, sCDKey)) continue;
        if (Codes_Refusal(sLower, oPC) != "") continue;

        string sLine = d.name + " - " + d.desc;
        if (Codes_DateKey(d.expiry) < 20990101) sLine += " (until " + d.expiry + ")";
        if (sList != "") sList += "\n";
        sList += sLine;
    }
    return sList;
}
