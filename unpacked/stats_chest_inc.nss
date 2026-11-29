// stats_chest_inc.nss - marks the Donations Chest's script-made stock.
//
// The Donations Chest log (roadmap: wiki-chest-stats, writer don_chest_dist)
// must tell a player's genuine donation apart from what a script put in the
// chest: the dev/test "cheat stock" (don_cheat_inc) and the per-reset
// donations loot (welloferuenter). The engine does not fire OnInvDisturbed for
// CreateItemOnObject, so script stock never produces a deposit row - but its
// WITHDRAWAL does, and a tester who takes cheat gear and puts it back would
// otherwise look like a donor.
//
// So every item a stocking script creates carries an item local, STATS_STOCK,
// for life: it travels with the item into a character's pack and the vault,
// and don_chest_dist logs it on every event. The reader drops "cheat" rows.
//
// Use: bracket the stocking call.
//     StatsChest_StockBegin(oChest);
//     ...create items in oChest...
//     StatsChest_StockEnd(oChest, STATS_STOCK_SEED);
// Begin remembers what is already there (on the chest, keyed by object id, so
// nothing is left on the items); End stamps whatever is new. An item that
// already carries a stamp keeps it.
//
// No #includes on purpose: it is pulled into welloferuenter alongside
// forge_inc and don_cheat_inc, and NWScript has no include guards.

const string STATS_STOCK_VAR   = "STATS_STOCK";
const int    STATS_STOCK_CHEAT = 1;
const int    STATS_STOCK_SEED  = 2;

void StatsChest_StockBegin(object oChest)
{
    object oItem = GetFirstItemInInventory(oChest);
    while (GetIsObjectValid(oItem))
    {
        SetLocalInt(oChest, "STC_" + ObjectToString(oItem), 1);
        oItem = GetNextItemInInventory(oChest);
    }
}

void StatsChest_StockEnd(object oChest, int nKind)
{
    object oItem = GetFirstItemInInventory(oChest);
    while (GetIsObjectValid(oItem))
    {
        string sKey = "STC_" + ObjectToString(oItem);
        if (!GetLocalInt(oChest, sKey) && !GetLocalInt(oItem, STATS_STOCK_VAR))
            SetLocalInt(oItem, STATS_STOCK_VAR, nKind);
        DeleteLocalInt(oChest, sKey);
        oItem = GetNextItemInInventory(oChest);
    }
}

// "cheat" / "seed" / "" - the stock column of statsdb.chest_events.
string StatsChest_StockLabel(object oItem)
{
    int n = GetLocalInt(oItem, STATS_STOCK_VAR);
    if (n == STATS_STOCK_CHEAT) return "cheat";
    if (n == STATS_STOCK_SEED)  return "seed";
    return "";
}
