// cbd_use - Hall of Champions sign OnUsed: open the menu.
#include "cbd_db"
void main()
{
    object oPC = GetLastUsedBy();
    if (!GetIsPC(oPC)) return;
    Cbd_InitDb();
    DeleteLocalInt(oPC, "cbd_mode");
    SetLocalInt(oPC, "cbd_off", 0);
    // Which board this sign shows: CBD_TIER on the placed sign (1 = the
    // boss-tier dummy's board, unset = the standard one). Carried on the PC so
    // the paging scripts, which only see the speaker, browse the same tier.
    SetLocalInt(oPC, "cbd_tier", GetLocalInt(OBJECT_SELF, "CBD_TIER"));
    ActionStartConversation(oPC, "", TRUE, FALSE);
}
