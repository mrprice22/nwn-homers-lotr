// mapx_exit - persistent map exploration, logout half (see mapx_inc).
//
// Run by mod_clientexit.nss with the leaving PC as OBJECT_SELF, before its
// ExportSingleCharacter, so the current area's map snapshot (or a completion
// the PC reached since the last 30-second scan) is in the saved .bic.

#include "mapx_inc"

void main()
{
    object oPC = OBJECT_SELF;
    if (!MapX_IsPlayer(oPC)) return;
    MapX_Scan(oPC, GetArea(oPC));
}
