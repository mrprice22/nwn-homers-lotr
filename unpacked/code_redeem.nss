// code_redeem.nss
// Module OnPlayerChat handler. Players type "Code:<name>" to redeem a code.
// One redemption per CD key per code. Codes can have an expiration date.
//
// To add a new code:
//   1. Add a case to GetCodeExpiration() with its YYYY-MM-DD expiration.
//   2. Add a matching case to ApplyCodeBenefit() that grants the reward.
// Codes are matched case-insensitively.
//
// A code can also be refused for a particular player before it is spent: see
// GetCodeRefusal() (NewToMiddleEarth is for accounts first seen
// on or after 2026-11-22: see bin/seed-code-veterans.py).

#include "chisel_inc"
#include "loot_inc"

const string CODE_DB     = "coderedeem";
const string CODE_PREFIX = "code:";

// Cumulative XP for character level 60, i.e. the last real row of the
// server's own experience table (hak_2da/exptable.2da, row 59 -> level 60).
// Keep this in sync with that file if the 41-60 curve is ever retuned. It is
// deliberately NOT taken from the retired HGLL accounting, whose total-to-60
// was ~17.5M and bears no relation to the published table.
const int XP_LEVEL_60 = 3581000;

// Returns the expiration date "YYYY-MM-DD" for sCodeLower, or "" if unknown.
string GetCodeExpiration(string sCodeLower)
{
    if (sCodeLower == "freelegendary") return "2026-07-01";
    if (sCodeLower == "defect20260516") return "2026-05-25";
    if (sCodeLower == "first100hours") return "2026-07-01";
    if (sCodeLower == "forgingahead") return "2026-07-15";
    if (sCodeLower == "amuletgift") return "2099-12-31";
    if (sCodeLower == "slottoken") return "2026-08-06";
    if (sCodeLower == "gottahavemoreammo") return "2026-08-08";

    // Season 3 launch (go-live 2026-12-01, all expire 30 days later).
    // Roadmap: s3-launch-promo-codes.
    if (sCodeLower == "thirdagedawns") return "2026-12-31";
    if (sCodeLower == "forgeanew") return "2026-12-31";
    if (sCodeLower == "secondbreakfast") return "2026-12-31";
    if (sCodeLower == "thirdagefounder") return "2026-12-31";
    if (sCodeLower == "newtomiddleearth") return "2026-12-31";

    // Make-good for rolled loot that lost its elemental immunity before the
    // 2026-12-04 fix (roadmap: lo-imm-affix-dropped): two Shards of Fate, so
    // the affected item can be reforged. One week only.
    if (sCodeLower == "fatemended") return "2026-12-11";
    return "";
}

// Apply the reward for sCodeLower to oPC. Return TRUE on success.
int ApplyCodeBenefit(string sCodeLower, object oPC)
{
    if (sCodeLower == "freelegendary")
    {
        // Absolute set: top the character up to exactly level 60 on the
        // published table. Never move XP downwards -- a character who has
        // banked XP past the last table row must not be docked by redeeming.
        if (GetXP(oPC) < XP_LEVEL_60) SetXP(oPC, XP_LEVEL_60);
        return TRUE;
    }
    if (sCodeLower == "defect20260516")
    {
        GiveXPToCreature(oPC, 25000);
        return TRUE;
    }
    if (sCodeLower == "first100hours")
    {
        CreateItemOnObject("rodoffirst100hou", oPC);
        return TRUE;
    }
    if (sCodeLower == "forgingahead")
    {
        int i;
        for (i = 0; i < 3; i++) CreateItemOnObject("forgekey", oPC);
        return TRUE;
    }
    if (sCodeLower == "amuletgift")
    {
        CreateItemOnObject("amuletgift", oPC);
        return TRUE;
    }
    if (sCodeLower == "slottoken")
    {
        CreateItemOnObject("slot_token", oPC);
        return TRUE;
    }
    if (sCodeLower == "gottahavemoreammo")
    {
        CreateItemOnObject("ammoreplicator", oPC);
        return TRUE;
    }
    if (sCodeLower == "thirdagedawns")
    {
        CreateItemOnObject("lo_fate_shard", oPC);
        return TRUE;
    }
    if (sCodeLower == "forgeanew")
    {
        int j;
        for (j = 0; j < 3; j++) CreateItemOnObject("forgekey", oPC);
        return TRUE;
    }
    if (sCodeLower == "secondbreakfast")
    {
        GiveXPToCreature(oPC, 25000);
        return TRUE;
    }
    if (sCodeLower == "thirdagefounder")
    {
        CreateItemOnObject("s3founderrod", oPC);
        return TRUE;
    }
    if (sCodeLower == "fatemended")
    {
        int k;
        for (k = 0; k < 2; k++) CreateItemOnObject("lo_fate_shard", oPC);
        return TRUE;
    }
    if (sCodeLower == "newtomiddleearth")
    {
        // Three rolled items at loot level 40: the chest_high profile is
        // exactly 3 rolls, rarity floor Uncommon, all categories, steered by
        // the player's wishlist. (Logged in lootdb as chest_high.)
        return Loot_RollProfile(40, "chest_high", oPC, oPC) > 0;
    }
    return FALSE;
}

void EnsureSchema()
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

// Returns "" when oPC may redeem sCodeLower, otherwise the message to show.
// Checked before the benefit is applied, so a refusal is never recorded.
string GetCodeRefusal(string sCodeLower, object oPC)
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

int IsCodeExpired(string sExpDate)
{
    sqlquery q = SqlPrepareQueryCampaign(CODE_DB,
        "SELECT date('now') > @exp");
    SqlBindString(q, "@exp", sExpDate);
    if (SqlStep(q)) return SqlGetInt(q, 0);
    return FALSE;
}

int HasRedeemed(string sCode, string sCDKey)
{
    sqlquery q = SqlPrepareQueryCampaign(CODE_DB,
        "SELECT 1 FROM redemptions WHERE code = @code AND cdkey = @cdkey");
    SqlBindString(q, "@code", sCode);
    SqlBindString(q, "@cdkey", sCDKey);
    return SqlStep(q);
}

void RecordRedemption(string sCode, string sCDKey)
{
    sqlquery q = SqlPrepareQueryCampaign(CODE_DB,
        "INSERT INTO redemptions (code, cdkey) VALUES (@code, @cdkey)");
    SqlBindString(q, "@code", sCode);
    SqlBindString(q, "@cdkey", sCDKey);
    SqlStep(q);
}

string TrimSpaces(string s)
{
    while (GetStringLength(s) > 0 && GetSubString(s, 0, 1) == " ")
        s = GetSubString(s, 1, GetStringLength(s) - 1);
    while (GetStringLength(s) > 0 &&
           GetSubString(s, GetStringLength(s) - 1, 1) == " ")
        s = GetSubString(s, 0, GetStringLength(s) - 1);
    return s;
}

void main()
{
    object oPC = GetPCChatSpeaker();
    if (!GetIsPC(oPC) && !GetIsDM(oPC)) return;

    string sMsg = GetPCChatMessage();

    // Engraver's Chisel weapon rename: if this PC has a rename pending, this
    // chat line is the new item name -- consume it and never broadcast it.
    // See chisel_inc.nss (dispatched from dmfi_activate / chisel_start).
    if (Chisel_HandleChat(oPC, sMsg))
    {
        SetPCChatMessage("");
        return;
    }

    int iPrefixLen = GetStringLength(CODE_PREFIX);
    if (GetStringLength(sMsg) < iPrefixLen) return;
    if (GetStringLowerCase(GetSubString(sMsg, 0, iPrefixLen)) != CODE_PREFIX)
        return;

    // Don't broadcast the code to the rest of the server.
    SetPCChatMessage("");

    string sCode = TrimSpaces(GetStringLowerCase(
        GetSubString(sMsg, iPrefixLen, GetStringLength(sMsg) - iPrefixLen)));
    if (sCode == "") return;

    EnsureSchema();

    string sExp = GetCodeExpiration(sCode);
    if (sExp == "")
    {
        SendMessageToPC(oPC, "Unknown redemption code.");
        return;
    }

    if (IsCodeExpired(sExp))
    {
        SendMessageToPC(oPC, "That code has expired (was valid until " +
                             sExp + ").");
        return;
    }

    string sCDKey = GetPCPublicCDKey(oPC);
    if (HasRedeemed(sCode, sCDKey))
    {
        SendMessageToPC(oPC, "You have already redeemed that code.");
        return;
    }

    string sRefusal = GetCodeRefusal(sCode, oPC);
    if (sRefusal != "")
    {
        SendMessageToPC(oPC, sRefusal);
        return;
    }

    if (!ApplyCodeBenefit(sCode, oPC))
    {
        SendMessageToPC(oPC, "Code redemption failed: no benefit configured.");
        return;
    }

    RecordRedemption(sCode, sCDKey);
    SendMessageToPC(oPC, "Code redeemed successfully!");
}
