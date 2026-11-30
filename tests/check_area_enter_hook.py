#!/usr/bin/env python3
"""Area OnEnter hook coverage (build-time smoke test).

Two systems ride on the area OnEnter event and both need it in EVERY area:

  * the anti-kiting area leash (unpacked/leash_to_area.nss), and
  * persistent map exploration + exploration XP (mapx_enter.nss, run from
    leash_to_area for every entering player - roadmap persistant-map-exploration).

Areas use ~40 different OnEnter scripts (quest spawners, trash cleaners, the
odd map revealer), so the rule is: every area's OnEnter must reach
leash_to_area, directly or through an ExecuteScript("...") chain. An area with
a blank OnEnter, or a new OnEnter script that forgets to chain it, fails the
build - otherwise exploration silently never tracks there and creatures can be
kited into it.

Fix a failure by adding  ExecuteScript("leash_to_area", OBJECT_SELF);  to the
area's OnEnter script, or by setting OnEnter to leash_to_area if it has none.

Scans unpacked/ directly. Exits 0 if every area passes, 1 otherwise.
"""

import glob
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UNPACKED = os.path.join(ROOT, "unpacked")
TARGET = "leash_to_area"
EXEC_RE = re.compile(r'ExecuteScript\s*\(\s*"([^"]+)"')


def exec_graph():
    graph = {}
    for path in glob.glob(os.path.join(UNPACKED, "*.nss")):
        resref = os.path.basename(path)[:-4].lower()
        with open(path, encoding="latin-1") as f:
            graph[resref] = {t.lower() for t in EXEC_RE.findall(f.read())}
    return graph


def reaching_set(graph):
    """Every script that is TARGET or ExecuteScripts its way to it."""
    reach = {TARGET} if TARGET in graph else set()
    changed = True
    while changed:
        changed = False
        for resref, targets in graph.items():
            if resref not in reach and targets & reach:
                reach.add(resref)
                changed = True
    return reach


def main():
    graph = exec_graph()
    if TARGET not in graph:
        print(f"{TARGET}.nss is missing from unpacked/")
        return 1
    reach = reaching_set(graph)
    bad = []
    for path in sorted(glob.glob(os.path.join(UNPACKED, "*.are.json"))):
        with open(path) as f:
            are = json.load(f)
        script = (are.get("OnEnter") or {}).get("value", "") or ""
        if script.lower() not in reach:
            bad.append((os.path.basename(path)[:-len(".are.json")], script))
    if bad:
        print(f"{len(bad)} area(s) whose OnEnter never reaches {TARGET}:")
        for area, script in bad:
            print(f"  {area}: OnEnter = {script or '<blank>'}"
                  + ("" if not script or script.lower() in graph
                     else " (script not found)"))
        print('Fix: chain ExecuteScript("leash_to_area", OBJECT_SELF); from the '
              "OnEnter script, or set OnEnter to leash_to_area.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
