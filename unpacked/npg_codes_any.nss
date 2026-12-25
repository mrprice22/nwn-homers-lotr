// npg_codes_any.nss
// New Player's Guide (npguide.dlg): conditional on the "Any codes for me?" list
// entry. Fills <CUSTOM6700> with the codes this player can still redeem and
// shows the list entry only when there is at least one; otherwise the next
// entry link ("you've used every code") is shown instead.
// Roadmap: npguide-season3-codes. Token range 6700-6709 is the guide's.

#include "codes_inc"

int StartingConditional()
{
    object oPC = GetPCSpeaker();
    string sList = Codes_ListFor(oPC);
    SetCustomToken(6700, sList);
    return sList != "";
}
