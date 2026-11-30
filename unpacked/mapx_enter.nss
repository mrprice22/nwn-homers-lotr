// mapx_enter - persistent map exploration, area OnEnter half (see mapx_inc).
//
// Run by leash_to_area.nss via ExecuteScript with the area as OBJECT_SELF, so
// GetEnteringObject() is still the entering PC.
//
//   1. Snapshot the area the PC just left (MAPX_CUR), so leaving by any door,
//      trigger or teleport saves that map - areas' OnExit scripts vary, this
//      does not depend on them. A PC who reached 90% there and left before the
//      next scan is completed (and paid) here.
//   2. Restore this area's remembered map.
//   3. Start the 30-second scan loop for this area.

#include "mapx_inc"

void main()
{
    object oPC   = GetEnteringObject();
    object oArea = OBJECT_SELF;
    if (!MapX_IsPlayer(oPC)) return;

    object oPrev = GetLocalObject(oPC, "MAPX_CUR");
    if (GetIsObjectValid(oPrev) && oPrev != oArea)
        MapX_Scan(oPC, oPrev);

    SetLocalObject(oPC, "MAPX_CUR", oArea);
    int nGen = GetLocalInt(oPC, "MAPX_GEN") + 1;
    SetLocalInt(oPC, "MAPX_GEN", nGen);

    if (MapX_IsSkipArea(oArea)) return;

    MapX_Restore(oPC, oArea);
    if (MapX_IsDone(oPC, GetResRef(oArea))) return;

    // Owned by the PC, so the loop dies with the PC object on logout.
    AssignCommand(oPC, DelayCommand(MAPX_TICK, MapX_Tick(oPC, oArea, nGen)));
}
