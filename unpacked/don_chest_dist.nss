// don_chest_dist.nss
// OnInvDisturbed for the Well of Eru Donations Chest (tag x2_easy_Chest2ff).
// Records every player deposit and withdrawal to statsdb.chest_events for the
// wiki's Benefactor / Most Generous awards (roadmap: wiki-chest-stats).
//
// This script only RECORDS. It never decides who earned credit: the abuse
// rules (credit only when a different account withdraws, own withdrawals
// cancel, each item credits a donor once, quick deposit-withdraw churn ignored,
// value floor + per-item cap, admins and cheat stock excluded) are applied by
// the wiki reader in GIT/nwn_manager (bin/nwn_wiki/players/chest.py), so every
// threshold can be retuned without a repack. See CLAUDE-stats.md.
//
// One INSERT per player action on the chest - never per tick or per hit.
#include "stats_db"
#include "stats_chest_inc"
#include "forge_inc"

const int DONDIST_VALUE_MAX = 2000000000;

// a + b, never below 0 and never past DONDIST_VALUE_MAX (32-bit ints wrap).
int DonDist_Add(int a, int b)
{
    if (a < 0) a = 0;
    if (b < 0) b = 0;
    if (a > DONDIST_VALUE_MAX - b) return DONDIST_VALUE_MAX;
    return a + b;
}

// n * m with the same clamp.
int DonDist_Mul(int n, int m)
{
    if (n <= 0 || m <= 0) return 0;
    if (n > DONDIST_VALUE_MAX / m) return DONDIST_VALUE_MAX;
    return n * m;
}

void main()
{
    object oPC = GetLastDisturbed();
    if (!GetIsPC(oPC)) return;

    int nType = GetInventoryDisturbType();
    string sAction = "remove";
    if (nType == INVENTORY_DISTURB_TYPE_ADDED) sAction = "add";

    object oItem = GetInventoryDisturbItem();
    string sItemUuid = "";
    string sResRef = "";
    string sTag = "";
    string sName = "";
    string sStock = "";
    int nStack = 0;
    int nUnit = -1;

    if (GetIsObjectValid(oItem))
    {
        sItemUuid = GetObjectUUID(oItem);
        sResRef = GetResRef(oItem);
        sTag = GetTag(oItem);
        sName = GetName(oItem);
        sStock = StatsChest_StockLabel(oItem);
        nStack = GetItemStackSize(oItem);
        if (nStack < 1) nStack = 1;

        // True value of one unit, priced by its enchantments (the forge's
        // override-immune valuation), not GetGoldPieceValue.
        nUnit = ForgeItemValue(oItem, TRUE);

        // A bag counts with what is in it: the bag is the thing handed over.
        // Logged as one unit worth the lot.
        if (GetHasInventory(oItem))
        {
            int nTotal = DonDist_Mul(nUnit, nStack);
            object oIn = GetFirstItemInInventory(oItem);
            while (GetIsObjectValid(oIn))
            {
                int nIn = GetItemStackSize(oIn);
                if (nIn < 1) nIn = 1;
                nTotal = DonDist_Add(nTotal,
                                     DonDist_Mul(ForgeItemValue(oIn, TRUE), nIn));
                oIn = GetNextItemInInventory(oItem);
            }
            nUnit = nTotal;
            nStack = 1;
        }
    }

    sqlquery q = SqlPrepareQueryCampaign(STATS_DB,
        "INSERT INTO chest_events (at, cdkey, player, uuid, pc, is_dm, action," +
        " item_uuid, resref, tag, name, stack, unit_value, stock) VALUES (" +
        "CAST(strftime('%s','now') AS INTEGER), @ck, @pl, @u, @pc, @dm, @a," +
        " @iu, @r, @t, @n, @s, @v, @st)");
    SqlBindString(q, "@ck", GetPCPublicCDKey(oPC));
    SqlBindString(q, "@pl", GetPCPlayerName(oPC));
    SqlBindString(q, "@u", GetObjectUUID(oPC));
    SqlBindString(q, "@pc", GetName(oPC));
    SqlBindInt(q, "@dm", GetIsDM(oPC));
    SqlBindString(q, "@a", sAction);
    SqlBindString(q, "@iu", sItemUuid);
    SqlBindString(q, "@r", sResRef);
    SqlBindString(q, "@t", sTag);
    SqlBindString(q, "@n", sName);
    SqlBindInt(q, "@s", nStack);
    SqlBindInt(q, "@v", nUnit);
    SqlBindString(q, "@st", sStock);
    SqlStep(q);
}
