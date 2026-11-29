// mod_level.nss - module OnPlayerLevelUp (Mod_OnPlrLvlUp in module.ifo.json).
//
// Fires once per completed level-up, levels 41-60 included (they are ordinary
// engine levels since the HGLL leveler was retired). Besides the level-up
// flourish it logs the level to statsdb.levelups for the wiki's First to 40 /
// First to 60 awards (roadmap: stat-levelup-log; stats_lvl_inc.nss,
// CLAUDE-stats.md). This is the ONLY writer, so a level-up is logged once; a
// level lost to XP loss and regained logs again, and the reader keeps the
// first.

#include "stats_lvl_inc"
#include "nwnx_creature"

void main()
{
    object oPC = GetPCLevellingUp();

    ApplyEffectToObject(DURATION_TYPE_INSTANT, EffectVisualEffect(VFX_FNF_MASS_HEAL), oPC);
//   SpeakString((GetName(oPC) + " has advanced a level!"), TALKVOLUME_SHOUT);

    if (!GetIsPC(oPC)) return;
    int nLevel = GetHitDice(oPC);
    StatsLvl_Record(oPC, nLevel, NWNX_Creature_GetClassByLevel(oPC, nLevel));
}
