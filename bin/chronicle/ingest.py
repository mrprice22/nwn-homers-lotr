#!/usr/bin/env python3
"""Season Chronicle: record every character's deeds from the data the server already keeps.

Roadmap: chronicle-deed-ingest (epic season-chronicle). Reads a season's campaign databases
READ-ONLY and appends normalized deeds to that season's chronicle store. The deed shape is
fate_core_llm's `WorldEvent` (DESIGN.md 15.2), so fate-gm's feed (M109) can ingest the store
as-is once it exists. Until then this store IS the season's deed record.

    python3 bin/chronicle/ingest.py --season nwn_homers_lotr_s3            # ingest
    python3 bin/chronicle/ingest.py --season nwn_homers_lotr_s3 --dry-run  # count, write nothing
    python3 bin/chronicle/ingest.py --season nwn_homers_lotr_s3 --stats    # what is recorded

Where things live:
  source  $NWN_HOME_DIR/database/*.sqlite3    (opened with ?mode=ro; never written)
  store   $NWN_HOME_DIR/chronicle/deeds.sqlite3
NWN_HOME_DIR comes from ~/GIT/<season>/server.env, the same way the other host tools find it.
The store sits beside the season's own data (on the ssd250 bind mount), so it is per season,
outside every git tree, and travels with the season's backups.

Idempotency: every deed has a stable `ext_id`. Event tables key on their row id. Counter
tables (bestiary deaths, quest cooldowns) key on the counter's value, so a run sees a new
death or completion as a new deed and a re-run sees nothing new. Faction standing is a
snapshot: a changed `updated_at` is one deed carrying the delta from the last snapshot seen.

Exclusions: rows flagged is_dm, and every CD key in admindb.admins (admins test on live).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GIT = REPO.parent
SOURCE_PREFIX = "nwn"

# The closed verb catalogue. fate-gm's feed contract (M109) declares the same list for this
# source; adding a verb here is a contract change there.
VERBS = {
    "slew_boss": "struck the killing blow on a boss",
    "helped_slay_boss": "was in the party that slew a boss",
    "server_first": "was first on the server to slay a creature",
    "reached_level": "reached a new character level",
    "explored_area": "explored an area for the first time",
    "was_slain_by": "was slain by a creature",
    "completed_quest": "completed a daily/weekly quest",
    "swore_allegiance": "declared for Good or Evil at the Well of Eru",
    "standing_changed": "gained or lost faction standing",
    "played_session": "played a session",
}


# --------------------------------------------------------------------------------------
# Season paths


def read_server_env(repo: Path) -> dict[str, str]:
    """The handful of vars we need out of server.env, without sourcing it."""
    env: dict[str, str] = {}
    p = repo / "server.env"
    if not p.exists():
        return env
    for line in p.read_text().splitlines():
        m = re.match(r"^\s*([A-Z_][A-Z0-9_]*)=(.*)$", line)
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip()
        v = v.split("#")[0].strip() if not v.startswith(('"', "'")) else v
        v = v.strip().strip('"').strip("'")
        env[k] = os.path.expandvars(v.replace("$HOME", os.path.expanduser("~")))
    return env


@dataclass
class Season:
    name: str
    repo: Path
    home: Path

    @property
    def db_dir(self) -> Path:
        return self.home / "database"

    @property
    def store(self) -> Path:
        return self.home / "chronicle" / "deeds.sqlite3"

    @property
    def source(self) -> str:
        return f"{SOURCE_PREFIX}:{self.name}"


def resolve_season(name: str) -> Season:
    repo = GIT / name
    env = read_server_env(repo)
    home = env.get("NWN_HOME_DIR")
    if not home:
        sys.exit(f"could not read NWN_HOME_DIR from {repo}/server.env")
    season = Season(name, repo, Path(home))
    if not season.db_dir.is_dir():
        sys.exit(f"no database dir at {season.db_dir} (is the ssd250 mount up?)")
    return season


# --------------------------------------------------------------------------------------
# Reading sources (read-only)


def _decode(raw: bytes) -> str:
    # NWN writes player-typed names in Windows-1252, everything else is ASCII/UTF-8.
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def open_ro(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    cx = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    cx.row_factory = sqlite3.Row
    cx.text_factory = _decode
    return cx


def has_table(cx: sqlite3.Connection, name: str) -> bool:
    return (
        cx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def iso_from_epoch(v: int | float | None) -> str | None:
    if v is None:
        return None
    return datetime.fromtimestamp(int(v), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_from_sqlite(v: str | None) -> str | None:
    # sqlite datetime('now') is UTC "YYYY-MM-DD HH:MM:SS".
    if not v:
        return None
    return v.strip().replace(" ", "T") + ("Z" if not v.endswith("Z") else "")


# --------------------------------------------------------------------------------------
# Deeds


@dataclass
class Deed:
    ext_id: str
    at: str
    actor_id: str
    actor_name: str
    cdkey: str
    verb: str
    weight: int
    target_id: str | None = None
    target_name: str | None = None
    place_id: str | None = None
    place_name: str | None = None
    detail: dict[str, object] = field(default_factory=dict)


class Context:
    """Lookups shared by every source: admins, area names, boss CRs."""

    def __init__(self, season: Season) -> None:
        self.season = season
        self.admins: set[str] = set()
        cx = open_ro(season.db_dir / "admindb.sqlite3")
        if cx and has_table(cx, "admins"):
            self.admins = {r["cdkey"] for r in cx.execute("SELECT cdkey FROM admins")}
        self.areas: dict[str, str] = {}
        graph = season.repo / "module-index" / "area_graph.json"
        if not graph.exists():
            graph = REPO / "module-index" / "area_graph.json"
        if graph.exists():
            for resref, a in json.loads(graph.read_text())["areas"].items():
                self.areas[resref] = a.get("name") or resref
        self.cr: dict[str, float] = {}
        bx = open_ro(season.db_dir / "bestiarydb.sqlite3")
        if bx and has_table(bx, "catalogue"):
            for r in bx.execute("SELECT resref, cr FROM catalogue"):
                if r["cr"] is not None:
                    self.cr[r["resref"]] = float(r["cr"])
        rx = open_ro(season.db_dir / "respawndb.sqlite3")
        if rx and has_table(rx, "boss_registry"):
            for r in rx.execute("SELECT resref, cr FROM boss_registry"):
                if r["cr"] is not None:
                    self.cr[r["resref"]] = float(r["cr"])

    def excluded(self, cdkey: str | None, is_dm: int | None = 0) -> bool:
        return bool(is_dm) or (cdkey or "") in self.admins

    def area(self, resref: str | None) -> str | None:
        return self.areas.get(resref or "", resref) if resref else None


def boss_weight(cr: float | None) -> int:
    if cr is None:
        return 3
    if cr >= 1500:
        return 5
    if cr >= 500:
        return 4
    if cr >= 100:
        return 3
    return 2


def level_weight(level: int) -> int:
    if level % 10 == 0:
        return 3
    return 2 if level > 40 else 1


def src_boss_kills(ctx: Context) -> list[Deed]:
    cx = open_ro(ctx.season.db_dir / "statsdb.sqlite3")
    if not cx or not has_table(cx, "boss_kills"):
        return []
    out: list[Deed] = []
    for r in cx.execute("SELECT * FROM boss_kills ORDER BY id"):
        if r["is_dm"]:
            continue
        boss = r["boss_resref"] or r["resref"]
        cr = ctx.cr.get(boss)
        uuids = json.loads(r["party_uuids"] or "[]") or [r["killer_uuid"]]
        names = json.loads(r["party_names"] or "[]") or [r["killer_name"]]
        cdkeys = json.loads(r["party_cdkeys"] or "[]") or [r["killer_cdkey"]]
        for uuid, name, cdkey in zip(uuids, names, cdkeys, strict=False):
            if not uuid or ctx.excluded(cdkey):
                continue
            killer = uuid == r["killer_uuid"]
            out.append(
                Deed(
                    ext_id=f"stats.boss_kills:{r['id']}:{uuid}",
                    at=iso_from_epoch(r["at"]) or "",
                    actor_id=uuid,
                    actor_name=name,
                    cdkey=cdkey,
                    verb="slew_boss" if killer else "helped_slay_boss",
                    weight=boss_weight(cr),
                    target_id=boss,
                    target_name=r["boss_name"],
                    place_id=r["area"],
                    place_name=ctx.area(r["area"]),
                    detail={
                        "cr": int(cr) if cr is not None else -1,
                        "party_n": int(r["party_n"] or 1),
                        "solo": int(r["solo"] or 0),
                        "fight_s": int(r["fight_s"] or 0),
                    },
                )
            )
    return out


def src_server_firsts(ctx: Context) -> list[Deed]:
    cx = open_ro(ctx.season.db_dir / "bestiarydb.sqlite3")
    if not cx or not has_table(cx, "server_first"):
        return []
    out: list[Deed] = []
    for r in cx.execute("SELECT * FROM server_first"):
        if not r["first_uuid"] or ctx.excluded(r["first_cdkey"]):
            continue
        cr = float(r["cr"]) if r["cr"] is not None else ctx.cr.get(r["resref"])
        out.append(
            Deed(
                ext_id=f"bst.server_first:{r['resref']}",
                at=iso_from_sqlite(r["first_at"]) or "",
                actor_id=r["first_uuid"],
                actor_name=r["first_name"],
                cdkey=r["first_cdkey"] or "",
                verb="server_first",
                weight=5 if (cr or 0) >= 60 else 3,
                target_id=r["resref"],
                detail={"cr": int(cr) if cr is not None else -1},
            )
        )
    return out


def src_levelups(ctx: Context) -> list[Deed]:
    cx = open_ro(ctx.season.db_dir / "statsdb.sqlite3")
    if not cx or not has_table(cx, "levelups"):
        return []
    out: list[Deed] = []
    for r in cx.execute("SELECT * FROM levelups ORDER BY id"):
        if ctx.excluded(r["cdkey"], r["is_dm"]):
            continue
        out.append(
            Deed(
                ext_id=f"stats.levelups:{r['id']}",
                at=iso_from_epoch(r["at"]) or "",
                actor_id=r["uuid"],
                actor_name=r["char_name"],
                cdkey=r["cdkey"],
                verb="reached_level",
                weight=level_weight(int(r["level"])),
                detail={"level": int(r["level"]), "class": int(r["class"] or -1)},
            )
        )
    return out


def src_area_explored(ctx: Context) -> list[Deed]:
    cx = open_ro(ctx.season.db_dir / "statsdb.sqlite3")
    if not cx or not has_table(cx, "area_explored"):
        return []
    out: list[Deed] = []
    for r in cx.execute("SELECT * FROM area_explored"):
        if ctx.excluded(r["cdkey"]):
            continue
        out.append(
            Deed(
                ext_id=f"stats.area_explored:{r['uuid']}:{r['area']}",
                at=iso_from_epoch(r["at"]) or "",
                actor_id=r["uuid"],
                actor_name=r["pc"],
                cdkey=r["cdkey"] or "",
                verb="explored_area",
                weight=1,
                place_id=r["area"],
                place_name=ctx.area(r["area"]),
            )
        )
    return out


def src_deaths(ctx: Context) -> list[Deed]:
    cx = open_ro(ctx.season.db_dir / "bestiarydb.sqlite3")
    if not cx or not has_table(cx, "deaths"):
        return []
    out: list[Deed] = []
    for r in cx.execute("SELECT * FROM deaths"):
        if ctx.excluded(r["cdkey"]) or not r["deaths"]:
            continue
        n = int(r["deaths"])
        out.append(
            Deed(
                ext_id=f"bst.deaths:{r['uuid']}:{r['resref']}:{n}",
                at=iso_from_sqlite(r["last_death"]) or "",
                actor_id=r["uuid"],
                actor_name=r["char_name"],
                cdkey=r["cdkey"],
                verb="was_slain_by",
                weight=1,
                target_id=r["resref"],
                detail={"times": n},
            )
        )
    return out


def src_quests(ctx: Context) -> list[Deed]:
    cx = open_ro(ctx.season.db_dir / "questcddb.sqlite3")
    if not cx or not has_table(cx, "quest_cd"):
        return []
    out: list[Deed] = []
    for r in cx.execute("SELECT * FROM quest_cd"):
        if ctx.excluded(r["cdkey"]):
            continue
        n = int(r["times_done"] or 1)
        out.append(
            Deed(
                ext_id=f"qcd.quest_cd:{r['uuid']}:{r['quest']}:{n}",
                at=iso_from_epoch(r["stamped_at"]) or "",
                actor_id=r["uuid"],
                actor_name=r["char_name"],
                cdkey=r["cdkey"] or "",
                verb="completed_quest",
                weight=2,
                target_id=r["quest"],
                detail={"times": n},
            )
        )
    return out


def src_sessions(ctx: Context) -> list[Deed]:
    cx = open_ro(ctx.season.db_dir / "playtimedb.sqlite3")
    if not cx or not has_table(cx, "sessions"):
        return []
    out: list[Deed] = []
    for r in cx.execute("SELECT * FROM sessions WHERE left_at IS NOT NULL ORDER BY id"):
        if ctx.excluded(r["cdkey"]):
            continue
        out.append(
            Deed(
                ext_id=f"ptm.sessions:{r['id']}",
                at=iso_from_sqlite(r["left_at"]) or "",
                actor_id=r["uuid"],
                actor_name=r["char_name"],
                cdkey=r["cdkey"] or "",
                verb="played_session",
                weight=0,
                detail={"minutes": round(float(r["minutes"] or 0), 1)},
            )
        )
    return out


def src_factions(ctx: Context, store: sqlite3.Connection | None) -> list[Deed]:
    """Faction standing is a snapshot. A changed row is one deed with the delta."""
    cx = open_ro(ctx.season.db_dir / "factiondb.sqlite3")
    if not cx or not has_table(cx, "faction_standing"):
        return []
    prev: dict[str, sqlite3.Row] = {}
    if store is not None:
        store.row_factory = sqlite3.Row
        prev = {r["uuid"]: r for r in store.execute("SELECT * FROM faction_snapshot")}
    out: list[Deed] = []
    for r in cx.execute("SELECT * FROM faction_standing"):
        if ctx.excluded(r["cdkey"]):
            continue
        p = prev.get(r["uuid"])
        if p is not None and int(p["updated_at"]) == int(r["updated_at"]):
            continue
        alleg = r["allegiance"]
        changed_side = p is None or p["allegiance"] != alleg
        dg = int(r["good_standing"]) - (int(p["good_standing"]) if p else 0)
        de = int(r["evil_standing"]) - (int(p["evil_standing"]) if p else 0)
        if not changed_side and dg == 0 and de == 0 and (p and p["oath"] == r["oath"]):
            continue
        out.append(
            Deed(
                ext_id=f"fac.standing:{r['uuid']}:{r['updated_at']}",
                at=iso_from_epoch(r["updated_at"]) or "",
                actor_id=r["uuid"],
                actor_name=r["char_name"],
                cdkey=r["cdkey"] or "",
                verb="swore_allegiance" if changed_side else "standing_changed",
                weight=2 if changed_side else 1,
                target_id=alleg,
                detail={
                    "allegiance": alleg,
                    "good": int(r["good_standing"]),
                    "evil": int(r["evil_standing"]),
                    "good_delta": dg,
                    "evil_delta": de,
                    "oath": r["oath"] or "",
                },
            )
        )
    return out


def faction_rows(ctx: Context) -> list[sqlite3.Row]:
    cx = open_ro(ctx.season.db_dir / "factiondb.sqlite3")
    if not cx or not has_table(cx, "faction_standing"):
        return []
    return list(cx.execute("SELECT * FROM faction_standing"))


# --------------------------------------------------------------------------------------
# The store

SCHEMA = """
CREATE TABLE IF NOT EXISTS deeds (
    ext_id      TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    at          TEXT NOT NULL,
    actor_id    TEXT NOT NULL,
    actor_name  TEXT,
    cdkey       TEXT,
    verb        TEXT NOT NULL,
    target_id   TEXT,
    target_name TEXT,
    place_id    TEXT,
    place_name  TEXT,
    weight      INTEGER NOT NULL,
    detail      TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS deeds_actor ON deeds(actor_id, at);
CREATE INDEX IF NOT EXISTS deeds_at ON deeds(at);
CREATE TABLE IF NOT EXISTS faction_snapshot (
    uuid TEXT PRIMARY KEY, allegiance TEXT, good_standing INTEGER, evil_standing INTEGER,
    oath TEXT, updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, added INTEGER NOT NULL,
    seen INTEGER NOT NULL
);
"""


def open_store(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(path, timeout=30)
    cx.executescript(SCHEMA)
    return cx


def collect(ctx: Context, store: sqlite3.Connection | None) -> list[Deed]:
    deeds: list[Deed] = []
    for fn in (
        src_boss_kills,
        src_server_firsts,
        src_levelups,
        src_area_explored,
        src_deaths,
        src_quests,
        src_sessions,
    ):
        deeds.extend(fn(ctx))
    deeds.extend(src_factions(ctx, store))
    bad = sorted({d.verb for d in deeds} - set(VERBS))
    if bad:
        sys.exit(f"unknown verbs {bad}: add them to VERBS (and to the feed contract)")
    return deeds


def write(store: sqlite3.Connection, ctx: Context, deeds: list[Deed]) -> int:
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    before = store.total_changes
    with store:
        store.executemany(
            "INSERT OR IGNORE INTO deeds(ext_id, source, at, actor_id, actor_name, cdkey, verb,"
            " target_id, target_name, place_id, place_name, weight, detail, ingested_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    d.ext_id, ctx.season.source, d.at, d.actor_id, d.actor_name, d.cdkey, d.verb,
                    d.target_id, d.target_name, d.place_id, d.place_name, d.weight,
                    json.dumps(d.detail, sort_keys=True), now,
                )
                for d in deeds
            ],
        )
        added = store.total_changes - before
        store.executemany(
            "INSERT INTO faction_snapshot(uuid, allegiance, good_standing, evil_standing, oath,"
            " updated_at) VALUES (?,?,?,?,?,?) ON CONFLICT(uuid) DO UPDATE SET"
            " allegiance=excluded.allegiance, good_standing=excluded.good_standing,"
            " evil_standing=excluded.evil_standing, oath=excluded.oath,"
            " updated_at=excluded.updated_at",
            [
                (r["uuid"], r["allegiance"], r["good_standing"], r["evil_standing"], r["oath"],
                 r["updated_at"])
                for r in faction_rows(ctx)
                if not ctx.excluded(r["cdkey"])
            ],
        )
        store.execute(
            "INSERT INTO runs(at, added, seen) VALUES (?,?,?)", (now, added, len(deeds))
        )
    return added


def print_stats(store: sqlite3.Connection) -> None:
    rows = store.execute("SELECT verb, COUNT(*), COUNT(DISTINCT actor_id) FROM deeds GROUP BY verb")
    print(f"{'verb':18s} {'deeds':>6s} {'chars':>6s}")
    for verb, n, chars in sorted(rows, key=lambda r: -r[1]):
        print(f"{verb:18s} {n:6d} {chars:6d}")
    total, chars, first, last = store.execute(
        "SELECT COUNT(*), COUNT(DISTINCT actor_id), MIN(at), MAX(at) FROM deeds"
    ).fetchone()
    print(f"{'total':18s} {total:6d} {chars:6d}   {first} .. {last}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--season", required=True, help="repo folder name, e.g. nwn_homers_lotr_s3")
    ap.add_argument("--dry-run", action="store_true", help="collect and count; write nothing")
    ap.add_argument("--stats", action="store_true", help="print what the store holds")
    args = ap.parse_args()

    season = resolve_season(args.season)
    ctx = Context(season)
    if args.stats:
        if not season.store.exists():
            sys.exit(f"no store yet at {season.store}")
        print_stats(sqlite3.connect(season.store))
        return 0
    if args.dry_run:
        store = sqlite3.connect(season.store) if season.store.exists() else None
        deeds = collect(ctx, store)
        known: set[str] = set()
        if store is not None:
            known = {r[0] for r in store.execute("SELECT ext_id FROM deeds")}
        new = [d for d in deeds if d.ext_id not in known]
        print(f"{season.source}: {len(deeds)} deeds seen, {len(new)} new (dry run, nothing written)")
        return 0
    store = open_store(season.store)
    deeds = collect(ctx, store)
    added = write(store, ctx, deeds)
    print(f"{season.source}: {len(deeds)} deeds seen, {added} new -> {season.store}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
