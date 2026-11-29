#!/usr/bin/env python3
"""Generate the Dungeon Solitaire GFF assets that are tedious to hand-write:
   - unpacked/ds_facedown.utp.json  (face-down card statue placeable)

The ds_attack / ds_choice conversations this used to emit are gone: the game is played
through the plugin's NUI card table (DsTableWindow.cs) now.
Run from anywhere; writes into the module's unpacked/ dir.
"""
import json, os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "unpacked"))

def rs(v):  return {"type": "resref", "value": v}
def cs(v):  return {"type": "cexostring", "value": v}
def by(v):  return {"type": "byte", "value": v}
def sh(v):  return {"type": "short", "value": v}
def dw(v):  return {"type": "dword", "value": v}
def wd(v):  return {"type": "word", "value": v}
def loc(v): return {"type": "cexolocstring", "value": {"0": v} if v else {}}
def lst(v): return {"type": "list", "value": v}

# ── ds_facedown.utp.json : a generic statue used for hidden/face-down cards ──────
facedown = {
    "__data_type": "UTP ",
    "AnimationState": by(0),
    "Appearance": dw(91),              # 91 = "Statue"
    "AutoRemoveKey": by(0),
    "BodyBag": by(0),
    "CloseLockDC": by(0),
    "Comment": cs("Dungeon Solitaire: face-down card. Spawned at runtime by the DungeonSolitaire plugin."),
    "Conversation": rs(""),
    "CurrentHP": sh(15),
    "Description": loc("A face-down card. Defeat the card in front of it to reveal what lies beneath."),
    "DisarmDC": by(0),
    "Faction": dw(1),
    "Fort": by(0),
    "Hardness": by(5),
    "HasInventory": by(0),
    "HP": sh(15),
    "Interruptable": by(1),
    "KeyName": cs(""),
    "KeyRequired": by(0),
    "Lockable": by(0),
    "Locked": by(0),
    "LocName": loc("Face-down card"),
    "OnClosed": rs(""), "OnDamaged": rs(""), "OnDeath": rs(""), "OnDisarm": rs(""),
    "OnHeartbeat": rs(""), "OnInvDisturbed": rs(""), "OnLock": rs(""), "OnMeleeAttacked": rs(""),
    "OnOpen": rs(""), "OnSpellCastAt": rs(""), "OnTrapTriggered": rs(""), "OnUnlock": rs(""),
    "OnUsed": rs(""), "OnUserDefined": rs(""),
    "OpenLockDC": by(0),
    "PaletteID": by(6),
    "Plot": by(1),
    "PortraitId": wd(0),
    "Ref": by(0),
    "Static": by(0),                   # non-static so the plugin can spawn/destroy it
    "Tag": cs("ds_facedown"),
    "TemplateResRef": rs("ds_facedown"),
    "TrapDetectable": by(0), "TrapDetectDC": by(0), "TrapDisarmable": by(0),
    "TrapFlag": by(0), "TrapOneShot": by(1), "TrapType": by(0),
    "Type": by(0),
    "Useable": by(1),                  # clickable so curious players can examine it
    "Will": by(0),
}
with open(os.path.join(ROOT, "ds_facedown.utp.json"), "w") as f:
    json.dump(facedown, f, indent=2)

print("wrote", os.path.join(ROOT, "ds_facedown.utp.json"))
