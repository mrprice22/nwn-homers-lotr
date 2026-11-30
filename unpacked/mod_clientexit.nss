// mod_clientexit - the module's Mod_OnClientLeav handler.
//
// Split out of hgll_client_exit.nss (roadmap: ll-hgll-split-cliententer). None
// of this is legendary-leveler work: it dismisses lingering epic summons,
// commits any Bank of Bree storage box still carried, snapshots persistent
// state and forces the .bic write.
//
// The leveler itself was deleted in full (roadmap: ll-hgll-remove-scripts), so
// there are no staged level-up picks to drop before the export any more.

#include "pers_state_inc"
#include "bank_box_inc"
#include "epic_summon_inc"
#include "mw_unlock_inc"
#include "fb_hench_inc"
#include "fat_inc"
#include "ptm_db"

void main()
{
    object PC = GetExitingObject();
    // Close this character's play-time row first: everything below can export
    // the .bic or touch other DBs, and the session length should not include
    // that housekeeping.
    Ptm_Close(PC);
    // Epic summons, MeaningWave guides and the Fell Beast live in the henchman
    // slot and don't auto-despawn on logout like summoned associates do. Their
    // master-lost heartbeat can't catch it either: a creature's heartbeat stops
    // once no player is in its area, so an orphan would stand there until
    // someone walks back in. Clean them all up here (fires on a crash or
    // timeout too, not only a clean logout).
    EpicSummon_Dismiss(PC);
    MW_DismissActiveGuide(PC);
    FB_DismissExisting(PC);
    // Safety net: if the player logs out mid-session with a Bank of Bree storage
    // box still in inventory (i.e. before finishing the banker dialog), commit it
    // here so the contents are not lost. No-op when no box is carried.
    CommitStrongBoxes(PC, "client_leave");
    CommitFamilyBoxes(PC, "client_leave");
    PersState_Snapshot(PC);
    // Soul-fatigue: freeze the stack queue exactly as it stands. fat_inc also
    // writes on every add and every expiry, so this is belt-and-braces - it
    // only ever catches the <=6s of ticker granularity since the last write.
    // Decay does not run while the character is gone.
    FAT_Save(PC);
    // Drop the ticker guard before the object is serialised: the server keeps a
    // player TURD for the session and hands these locals back on reconnect, and
    // a guard with no ticker behind it wedges decay permanently. mod_cliententer
    // clears it again on the way in - this just stops it ever being stored.
    FAT_ClearTickGuard(PC);
    // Persistent map exploration: snapshot the current area's map into the
    // character DB before the export below (mapx_inc.nss).
    ExecuteScript("mapx_exit", PC);
    // Force BIC write so the amulet (if any) and any other inventory /
    // BIC-resident state from this session survive a logout that beats
    // the next pc_export_inc auto-save tick.
    ExportSingleCharacter(PC);
}
