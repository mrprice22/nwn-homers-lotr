#!/usr/bin/env python3
"""Seed the "returning player" list behind the NewToMiddleEarth promo code.

`unpacked/code_redeem.nss` refuses NewToMiddleEarth to any account seen in an
earlier season: the login name OR the public CD key. Both are matched because a
login name changes in seconds, but a CD key does not. The script reads that list
from the `veterans` table of the realm's own `coderedeem` campaign DB. This
script fills it from what earlier seasons left on disk:

  * `<NWN_RUN_DIR>/activity-sessions.json`: every session's login name + CD key
  * `<NWN_HOME_DIR>/servervault/<CDKEY>/`: every account that ever saved a
    character (this reaches back before the activity log began)

    python3 bin/seed-code-veterans.py                       # dry run, this realm
    python3 bin/seed-code-veterans.py --apply               # write it
    python3 bin/seed-code-veterans.py --realm ../nwn_homers_lotr_s3 --apply

**Run it again after the go-live DB wipe.** That wipe deletes `coderedeem`
along with this table, and the code fails closed on an empty table ("isn't
available yet"), so it can never treat every account as new. Re-running is
harmless: rows are upserted and nothing is deleted.

Nothing leaves the box, and the shared DBs (meritdb/admindb) are never
touched. `coderedeem` is per-realm.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GIT_ROOT = REPO.parent
DEFAULT_SOURCES = ("nwn_homers_lotr_s1", "nwn_homers_lotr_s2")
CDKEY_RE = re.compile(r"^[A-Z0-9]{8}$")

# Must match EnsureSchema() in unpacked/code_redeem.nss.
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


def collect(repo: Path) -> tuple[set[str], set[str]]:
    """(names, cdkeys) seen on one earlier season's realm."""
    env = load_env(repo)
    names: set[str] = set()
    keys: set[str] = set()
    run_dir = env.get("NWN_RUN_DIR")
    home_dir = env.get("NWN_HOME_DIR")
    if not run_dir or not home_dir:
        raise SystemExit(f"{repo}: server.env has no NWN_RUN_DIR / NWN_HOME_DIR")

    sessions = Path(run_dir) / "activity-sessions.json"
    if sessions.is_file():
        for s in json.loads(sessions.read_text(encoding="utf-8")).get("sessions", []):
            name = (s.get("player") or "").strip().lower()
            key = (s.get("cdkey") or "").strip().upper()
            if name:
                names.add(name)
            if CDKEY_RE.match(key):
                keys.add(key)
    else:
        print(f"  warning: {sessions} not found", file=sys.stderr)

    vault = Path(home_dir) / "servervault"
    if vault.is_dir():
        for d in vault.iterdir():
            if d.is_dir() and CDKEY_RE.match(d.name.upper()):
                keys.add(d.name.upper())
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
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = ap.parse_args()

    names: set[str] = set()
    keys: set[str] = set()
    for src in args.source or DEFAULT_SOURCES:
        repo = GIT_ROOT / src
        n, k = collect(repo)
        print(f"{src}: {len(n)} login names, {len(k)} CD keys")
        names |= n
        keys |= k
    print(f"total (deduped): {len(names)} login names, {len(keys)} CD keys")

    env = load_env(args.realm.resolve())
    home = env.get("NWN_HOME_DIR")
    if not home:
        print(f"{args.realm}: server.env has no NWN_HOME_DIR", file=sys.stderr)
        return 1
    db = Path(home) / "database" / "coderedeem.sqlite3"
    if not args.apply:
        print(f"would upsert into {db} (dry run; pass --apply)")
        return 0

    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db), timeout=30.0)
    try:
        for stmt in SCHEMA:
            con.execute(stmt)
        with con:
            con.executemany("INSERT OR IGNORE INTO veterans(kind, value) VALUES('name', ?)",
                            [(n,) for n in sorted(names)])
            con.executemany("INSERT OR IGNORE INTO veterans(kind, value) VALUES('cdkey', ?)",
                            [(k,) for k in sorted(keys)])
        rows = con.execute("SELECT kind, COUNT(*) FROM veterans GROUP BY kind").fetchall()
    finally:
        con.close()
    print(f"wrote {db}: " + ", ".join(f"{k}={c}" for k, c in rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
