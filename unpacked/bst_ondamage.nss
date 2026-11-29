// bst_ondamage - wrapped creature OnDamaged: record PC damage contributors.
//
// Installed by bst_install. Records each distinct PC that has dealt damage to
// this creature (walking the summon/henchman master chain to the owning PC) so
// bst_ondeath can tell Solo from Party kills and credit every contributor.
// Always chains the creature's original OnDamaged handler.
//
// Also feeds the boss enrage-on-retreat system (enr_inc): registry bosses
// mark each damaging PC as "engaged" here; ENR_OnBossDamaged no-ops for
// everything else (cached one-query registry check).
//
// And starts the Season 3 boss-kill fight clock (stats_boss_inc, roadmap
// stat-boss-kill-log): a local stamped on the hit that opens a fight, read by
// bst_ondeath's StatsBoss_Record. No DB write here.

#include "enr_inc"
#include "stats_boss_inc"

void main()
{
    object oCre = OBJECT_SELF;

    // Any damage, attributed or not, cancels a pending boss out-of-combat reset
    // (roadmap the-rancid-skinner-green-imortal-of-khamul). No-op for anything
    // that is not a boss damaged this life.
    ENR_NoteDamage(oCre);

    object oDmg = GetLastDamager(oCre);
    // Summons, henchmen, familiars, animal companions -> credit the owning PC.
    while (GetIsObjectValid(GetMaster(oDmg))) oDmg = GetMaster(oDmg);

    if (GetIsPC(oDmg) && !GetIsDM(oDmg))
    {
        int nN = GetLocalInt(oCre, "bst_ctrb_n");
        int i;
        int bFound = FALSE;
        for (i = 0; i < nN; i++)
        {
            if (GetLocalObject(oCre, "bst_ctrb_" + IntToString(i)) == oDmg)
            {
                bFound = TRUE;
                break;
            }
        }
        if (!bFound)
        {
            SetLocalObject(oCre, "bst_ctrb_" + IntToString(nN), oDmg);
            SetLocalInt(oCre, "bst_ctrb_n", nN + 1);
        }

        // Boss kill log: stamp the fight start on the hit that opens a fight.
        // Must run BEFORE ENR_OnBossDamaged, which sets the enr_snap marker
        // this reads to tell a new fight (or a post-reset one) from a running
        // one.
        StatsBoss_NoteDamage(oCre);

        // Enrage-on-retreat: registry bosses track this PC as engaged.
        ENR_OnBossDamaged(oCre, oDmg);
    }

    // Chain the creature's original OnDamaged handler, if any.
    string sOrig = GetLocalString(oCre, "bst_orig_dmg");
    if (sOrig != "") ExecuteScript(sOrig, oCre);
}
