#!/usr/bin/env python3
"""gen-iprp-immuncost.py — write hak_2da/iprp_immuncost.2da (packed into lotr_rules.hak).

WHY THIS EXISTS
---------------
The rolled-loot elemental-immunity affixes (loot/affixes.json, imm_*) climb in
5% steps from 5% to 50%. Stock iprp_immuncost.2da has only rows 1-7 (5, 10, 25,
50, 75, 90, 100%); CEP 2.71 extends it with 1%-step rows 51..150, but labels
those rows with strrefs into a newer cep.tlk that neither our clients nor
lotr.tlk carry. lotr_iprp.hak (2026-05-31) fixed the blank labels by shadowing
the whole table with the stock 8 rows -- and from then on every property on
rows 51..150 was rejected by the engine: ItemPropertyDamageImmunity() returned
an invalid property, and a GFF-loaded copy (the loot_ipdonor item) lost all 60
of its properties on creation. Every rolled immunity affix was skipped with
"LOOT: affix 'imm_*' built the wrong property (type -1 cost -1 ...)".
(roadmap: lo-imm-affix-dropped)

This table is the union: rows 0-7 exactly as stock (dialog.tlk strrefs
1015-1021, so every pre-existing item reads the same), rows 8-50 empty, rows
51-150 = (row - 50)% with labels from lotr.tlk's fixed block
(bin/build-lotr-tlk iprp_immun_strref()). Value/Cost match CEP 2.71's rows
exactly, so item prices -- and loot/_costs.json -- do not move.

It goes in lotr_rules.hak (first in the module's hak list), which outranks both
lotr_iprp.hak and the CEP top hak.

Usage:
    python3 bin/gen-iprp-immuncost.py           # write the table
    python3 bin/gen-iprp-immuncost.py --check   # exit 1 if the file is stale
"""
import argparse
import importlib.machinery
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "hak_2da" / "iprp_immuncost.2da"
TLK_BUILDER = REPO / "bin" / "build-lotr-tlk"

# Stock rows 1-7: (strref in dialog.tlk, percent, cost).
STOCK = [(1015, 5, 0.5), (1016, 10, 1), (1017, 25, 1.5), (1018, 50, 2.25),
         (1019, 75, 3), (1020, 90, 4), (1021, 100, 5)]
FIRST_PCT_ROW = 51     # row 51 = 1% ... row 150 = 100% (CEP 2.71's layout)
LAST_ROW = 150


def _tlk():
    spec = importlib.util.spec_from_file_location(
        "build_lotr_tlk", TLK_BUILDER,
        loader=importlib.machinery.SourceFileLoader("build_lotr_tlk", str(TLK_BUILDER)))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _num(x):
    return ("%.2f" % x).rstrip("0").rstrip(".")


def rows():
    """[(row, name, label, value, cost)] for every row 0..LAST_ROW."""
    tlk = _tlk()
    out = [(0, "****", "Random", "0", "0")]
    for i, (strref, pct, cost) in enumerate(STOCK, start=1):
        out.append((i, str(strref), "%d%%" % pct, str(pct), _num(cost)))
    for r in range(len(out), FIRST_PCT_ROW):
        out.append((r, "****", "****", "****", "****"))
    for r in range(FIRST_PCT_ROW, LAST_ROW + 1):
        pct = r - FIRST_PCT_ROW + 1
        out.append((r, str(tlk.iprp_immun_strref(pct)), "%d%%" % pct, str(pct),
                    _num(pct * 0.05)))
    return out


def render():
    lines = ["2DA V2.0", "", "%-10s %-9s %-7s %-6s %s" % ("", "Name", "Label", "Value", "Cost")]
    for r, name, label, value, cost in rows():
        lines.append("%-10s %-9s %-7s %-6s %s" % (r, name, label, value, cost))
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if the file is stale")
    args = ap.parse_args()
    want = render()
    have = OUT.read_text(encoding="latin-1") if OUT.exists() else None
    if args.check:
        if have != want:
            print("FAIL: %s is stale - run python3 bin/gen-iprp-immuncost.py"
                  % OUT.relative_to(REPO), file=sys.stderr)
            return 1
        print("ok: %s current" % OUT.relative_to(REPO))
        return 0
    if have == want:
        print("unchanged: %s" % OUT.relative_to(REPO))
    else:
        OUT.write_text(want, encoding="latin-1")
        print("wrote %s (%d rows)" % (OUT.relative_to(REPO), len(rows())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
