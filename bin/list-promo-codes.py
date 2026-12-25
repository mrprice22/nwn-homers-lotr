#!/usr/bin/env python3
"""Print all promo/redemption codes.

The code table (name, expiry, whether the New Player's Guide lists it, and the
plain description she reads out) lives in unpacked/codes_inc.nss; the reward
each code grants is still coded in ApplyCodeBenefit() in code_redeem.nss, so
the BENEFIT column is inferred from that block.
"""

import re
import sys
from datetime import date
from pathlib import Path

UNPACKED = Path(__file__).parent.parent / "unpacked"
TABLE = UNPACKED / "codes_inc.nss"
SCRIPT = UNPACKED / "code_redeem.nss"

# Descriptions inferred from the ApplyCodeBenefit block.
# Each entry is (pattern-to-match-in-benefit-block, human-readable note).
BENEFIT_PATTERNS = [
    (r'Loot_RollProfile\((\d+),\s*"([^"]+)"', lambda m: f'Rolls a "{m.group(2)}" loot drop at level {m.group(1)} (new players only)'),
    (r'SetXP\(oPC,\s*(\w+)\)',         lambda m: f"Sets XP to {m.group(1)}"),
    (r'GiveXPToCreature\(oPC,\s*(\d+)\)', lambda m: f"Grants {int(m.group(1)):,} XP"),
    (r'for.*?<\s*(\d+).*?CreateItemOnObject\("([^"]+)"', lambda m: f'Creates item "{m.group(2)}" x{m.group(1)}'),
    (r'CreateItemOnObject\("([^"]+)",\s*oPC\)', lambda m: f'Creates item "{m.group(1)}"'),
]

# One Codes_Def() case: name, expiry, announce, desc, in that order.
CASE_RE = re.compile(
    r'case\s+\d+\s*:\s*'
    r'd\.name\s*=\s*"([^"]+)"\s*;\s*'
    r'd\.expiry\s*=\s*"(\d{4}-\d{2}-\d{2})"\s*;\s*'
    r'd\.announce\s*=\s*(TRUE|FALSE)\s*;\s*'
    r'd\.desc\s*=\s*"([^"]*)"\s*;',
    re.S)


def parse_codes(table_src: str, benefit_src: str) -> dict[str, dict]:
    """Return {lowercase code: {name, expiry, announce, desc, benefit}}."""
    codes: dict[str, dict] = {}
    for name, expiry, announce, desc in CASE_RE.findall(table_src):
        codes[name.lower()] = {"name": name, "expiry": expiry,
                               "announce": announce == "TRUE", "desc": desc,
                               "benefit": ""}

    # ApplyCodeBenefit: if (sCodeLower == "xxx") { ... }
    for code, body in re.findall(
            r'if\s*\(\s*sCodeLower\s*==\s*"([^"]+)"\s*\)\s*\{([^}]+)\}',
            benefit_src, re.DOTALL):
        if code not in codes:
            continue
        note = ""
        for pattern, describe in BENEFIT_PATTERNS:
            m = re.search(pattern, body, re.DOTALL)
            if m:
                note = describe(m)
                break
        if not note:
            note = body.strip().splitlines()[0].strip()
        codes[code]["benefit"] = note
    return codes


def main() -> None:
    for p in (TABLE, SCRIPT):
        if not p.exists():
            print(f"ERROR: {p} not found", file=sys.stderr)
            sys.exit(1)

    codes = parse_codes(TABLE.read_text(), SCRIPT.read_text())
    if not codes:
        print("No codes found.")
        return
    declared = re.search(r'CODES_COUNT\s*=\s*(\d+)', TABLE.read_text())
    if declared and int(declared.group(1)) != len(codes):
        print(f"WARNING: CODES_COUNT is {declared.group(1)} but {len(codes)} "
              f"cases were parsed -- codes past the count are never matched",
              file=sys.stderr)
    for code, info in codes.items():
        if not info["benefit"]:
            print(f"WARNING: {info['name']} has no ApplyCodeBenefit case "
                  f"(redeeming it fails)", file=sys.stderr)

    today = date.today().isoformat()
    col_w = max(len(i["name"]) for i in codes.values()) + 2

    print(f"{'CODE':<{col_w}}  {'EXPIRES':<12}  {'STATUS':<8}  {'GUIDE':<5}  "
          f"{'GIVES (as the guide says it)':<40}  BENEFIT")
    print("-" * (col_w + 120))
    for code, info in sorted(codes.items()):
        status = "EXPIRED" if info["expiry"] < today else "active "
        guide = "yes" if info["announce"] else "no"
        print(f"{info['name']:<{col_w}}  {info['expiry']:<12}  {status:<8}  "
              f"{guide:<5}  {info['desc']:<40}  {info['benefit']}")


if __name__ == "__main__":
    main()
