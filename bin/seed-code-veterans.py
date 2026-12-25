#!/usr/bin/env python3
"""Seed the "returning player" list behind the NewToMiddleEarth promo code.

`unpacked/code_redeem.nss` refuses NewToMiddleEarth to any account seen in an
earlier season: the login name OR the public CD key. Both are matched because a
login name changes in seconds, but a CD key does not. The script reads that list
from the `veterans` table of the realm's own `coderedeem` campaign DB. This
script fills it from what earlier seasons left on disk:

  * `<NWN_RUN_DIR>/activity-sessions.json`: every session's login name + CD key,
    with the time it joined
  * `<NWN_HOME_DIR>/servervault/<CDKEY>/`: every account that ever saved a
    character (this reaches back before the activity log began); dated by the
    directory's birth time

**Only accounts first seen BEFORE `--cutoff` (default 2026-11-22) are veterans.**
Anyone who first joined on or after it still counts as new, so the late-S2
arrivals can redeem the code. A name or key with no date at all (a vault dir
whose birth time the filesystem cannot report) counts as a veteran: when in
doubt, refuse. `NEWCOMER_OVERRIDES` below lists the accounts the admin has
ruled new despite older history.

    python3 bin/seed-code-veterans.py                       # dry run, this realm
    python3 bin/seed-code-veterans.py --apply               # write it
    python3 bin/seed-code-veterans.py --realm ../nwn_homers_lotr_s3 --apply

**Run it again after the go-live DB wipe.** That wipe deletes `coderedeem`
along with this table, and the code fails closed on an empty table ("isn't
available yet"), so it can never treat every account as new. Re-running is
harmless: the table is replaced wholesale in one transaction, so a rule change
(a later cutoff, a new override) also takes rows OUT. The table is purely
derived; nothing else writes it.

Nothing leaves the box, and the shared DBs (meritdb/admindb) are never
touched. `coderedeem` is per-realm.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GIT_ROOT = REPO.parent
DEFAULT_SOURCES = ("nwn_homers_lotr_s1", "nwn_homers_lotr_s2")
CDKEY_RE = re.compile(r"^[A-Z0-9]{8}$")

# First seen on or after this date (server local time) = new to Middle-earth.
DEFAULT_CUTOFF = "2026-11-22"

# Accounts the admin ruled new even though they show older history. Matched
# exactly like the in-game check: lowercased login name, uppercased CD key.
# List both the name and the key, or the other one still refuses.
NEWCOMER_OVERRIDES = {
    # Dungeon_Denizon: first S2 login 2026-11-22, but one hour on S1 on
    # 2026-06-23 (a character named "muler"). Admin ruled new, 2026-11-29.
    ("name", "dungeon_denizon"),
    ("cdkey", "UP6AJCKH"),
}

# Must match Codes_EnsureSchema() in unpacked/codes_inc.nss.
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS redemptions ("
    " code TEXT NOT NULL, cdkey TEXT NOT NULL,"
    " redeemed_at TEXT NOT NULL DEFAULT (datetime('now')),"
    " PRIMARY KEY (code, cdkey))",
    "CREATE TABLE IF NOT EXISTS veterans ("
    " kind TEXT NOT NULL, value TEXT NOT NULL,"
    " PRIMARY KEY (kind, value))",
)


def load_env(repo: Path) -> dict[str, str]:
    """server.env as a plain dict, without sourcing it (same rules as bin/prod-busy)."""
    out: dict[str, str] = {}
    for name in ("server.env", "server.env.local"):
        p = repo / name
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip()
            if not k.replace("_", "").isalnum():
                continue
            v = v.split("#", 1)[0].strip().strip('"').strip("'")
            out[k] = os.path.expandvars(v.replace("$HOME", str(Path.home())))
    return out


def note(seen: dict[str, str], value: str, when: str) -> None:
    """Keep the EARLIEST time per value; "" (undated) sorts first, so it wins."""
    if value not in seen or when < seen[value]:
        seen[value] = when


def birth_time(path: Path) -> str:
    """ISO local time the directory was created, or "" when the FS can't say."""
    try:
        out = subprocess.run(["stat", "-c", "%W", str(path)], capture_output=True,
                             text=True, check=True).stdout.strip()
        epoch = int(out)
    except (subprocess.CalledProcessError, ValueError, OSError):
        return ""
    return datetime.fromtimestamp(epoch).isoformat(timespec="seconds") if epoch > 0 else ""


def collect(repo: Path) -> tuple[dict[str, str], dict[str, str]]:
    """({name: first seen}, {cdkey: first seen}) on one earlier season's realm."""
    env = load_env(repo)
    names: dict[str, str] = {}
    keys: dict[str, str] = {}
    run_dir = env.get("NWN_RUN_DIR")
    home_dir = env.get("NWN_HOME_DIR")
    if not run_dir or not home_dir:
        raise SystemExit(f"{repo}: server.env has no NWN_RUN_DIR / NWN_HOME_DIR")

    sessions = Path(run_dir) / "activity-sessions.json"
    if sessions.is_file():
        for s in json.loads(sessions.read_text(encoding="utf-8")).get("sessions", []):
            name = (s.get("player") or "").strip().lower()
            key = (s.get("cdkey") or "").strip().upper()
            when = (s.get("join") or "").strip()
            if name:
                note(names, name, when)
            if CDKEY_RE.match(key):
                note(keys, key, when)
    else:
        print(f"  warning: {sessions} not found", file=sys.stderr)

    vault = Path(home_dir) / "servervault"
    if vault.is_dir():
        for d in vault.iterdir():
            if d.is_dir() and CDKEY_RE.match(d.name.upper()):
                note(keys, d.name.upper(), birth_time(d))
    else:
        print(f"  warning: {vault} not found", file=sys.stderr)
    return names, keys


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--realm", type=Path, default=REPO,
                    help="repo whose coderedeem DB to seed (default: this repo)")
    ap.add_argument("--source", action="append",
                    help="earlier-season repo name under ~/GIT (repeatable; "
                         f"default: {', '.join(DEFAULT_SOURCES)})")
    ap.add_argument("--cutoff", default=DEFAULT_CUTOFF,
                    help="first seen on or after this YYYY-MM-DD = still new "
                         f"(default: {DEFAULT_CUTOFF})")
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = ap.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.cutoff):
        ap.error("--cutoff must be YYYY-MM-DD")

    names: dict[str, str] = {}
    keys: dict[str, str] = {}
    for src in args.source or DEFAULT_SOURCES:
        n, k = collect(GIT_ROOT / src)
        print(f"{src}: {len(n)} login names, {len(k)} CD keys")
        for v, w in n.items():
            note(names, v, w)
        for v, w in k.items():
            note(keys, v, w)
    print(f"total (deduped): {len(names)} login names, {len(keys)} CD keys")

    seen = [("name", v, w) for v, w in names.items()] + \
           [("cdkey", v, w) for v, w in keys.items()]
    rows = sorted((k, v) for k, v, w in seen
                  if w < args.cutoff and (k, v) not in NEWCOMER_OVERRIDES)
    newcomers = sorted((r for r in seen if (r[0], r[1]) not in set(rows)),
                       key=lambda r: (r[2], r[0], r[1]))
    print(f"veterans (first seen before {args.cutoff}): {len(rows)} rows")
    print(f"still new ({len(newcomers)}):")
    for kind, value, when in newcomers:
        why = "override" if (kind, value) in NEWCOMER_OVERRIDES else f"first seen {when}"
        print(f"  {kind:5}  {value:24}  {why}")
    if not rows:
        print("refusing to write an empty table", file=sys.stderr)
        return 1

    env = load_env(args.realm.resolve())
    home = env.get("NWN_HOME_DIR")
    if not home:
        print(f"{args.realm}: server.env has no NWN_HOME_DIR", file=sys.stderr)
        return 1
    db = Path(home) / "database" / "coderedeem.sqlite3"
    if not args.apply:
        print(f"would replace the veterans table in {db} (dry run; pass --apply)")
        return 0

    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db), timeout=30.0)
    try:
        for stmt in SCHEMA:
            con.execute(stmt)
        with con:
            con.execute("DELETE FROM veterans")
            con.executemany("INSERT INTO veterans(kind, value) VALUES(?, ?)", rows)
        counts = con.execute("SELECT kind, COUNT(*) FROM veterans GROUP BY kind").fetchall()
    finally:
        con.close()
    print(f"wrote {db}: " + ", ".join(f"{k}={c}" for k, c in counts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
