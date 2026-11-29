// don_cheat_close.nss
// OnClosed for the Well of Eru Donations Chest (tag x2_easy_Chest2ff).
// Re-stocks the best-in-slot cheat table every time the chest is shut, so any
// item a player just took is back for the next visitor - one copy, never more.
// Master switch: DON_CHEAT_ENABLED in don_cheat_inc.nss.
//
// Every restocked item is stamped as cheat stock (stats_chest_inc), so the
// Donations Chest log (don_chest_dist, roadmap: wiki-chest-stats) can tell it
// apart from a player's donation.
#include "don_cheat_inc"
#include "stats_chest_inc"

void main()
{
    if (!DON_CHEAT_ENABLED) return;
    StatsChest_StockBegin(OBJECT_SELF);
    DonCheatRestock(OBJECT_SELF);
    StatsChest_StockEnd(OBJECT_SELF, STATS_STOCK_CHEAT);
}
