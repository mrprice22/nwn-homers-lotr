#!/usr/bin/env python3
"""Local web GUI for editing the `ideas` backlog in roadmap.yaml.

roadmap.yaml is the source of truth for the public dev roadmap AND the merit-
tracking backlog (shipped player ideas credit a submitter with Merit). It is
edited constantly and typo-prone in the places that matter most: player names,
group ids, statuses, and dupe_of references. This tool serves a small browser
form whose pickers are sourced from the file's own existing values, so those
fields can't drift on a typo. It validates with gen-roadmap.py's own validate()
before writing, and only rewrites the `ideas:` block (the last top-level key),
preserving the header comments and the meta/groups/redemption/housing blocks
verbatim. Per-item leading comment blocks (the section headers) travel with
their item by id.

Usage:
    python3 bin/roadmap-editor.py            # serve + open a browser
    python3 bin/roadmap-editor.py --serve    # serve only (used by the systemd unit)
    python3 bin/roadmap-editor.py --port N   # bind a different port (default 8765)
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import hashlib
import html
import importlib.util
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import webbrowser
from contextlib import redirect_stderr
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import roadmap_auth as AUTH   # noqa: E402  (path set up immediately above)
import roadmap_merit as MERIT   # noqa: E402  (meritdb access, shared with the CLI)
import roadmap_public as PUBLIC   # noqa: E402  (the redacted anonymous projection)
import roadmap_status as SERVER_STATUS   # noqa: E402  (the /status page, fed by bin/netmon)

REPO = Path(__file__).resolve().parent.parent
YAML_PATH = REPO / "roadmap.yaml"
#: Duplicate-pair suggestions for the /dupes review page. A sidecar, NOT part
#: of roadmap.yaml: it holds a machine's guesses plus your verdicts on them, and
#: nothing downstream of the roadmap should ever read a guess. Absent is fine --
#: the page then says there is nothing to review.
DUPES_PATH = REPO / "dupe-suggestions.json"
# Thread-matching proposals from nwnbot: which existing Discord thread each
# roadmap idea is probably already tracking. A sidecar for the same reason
# DUPES_PATH is one - it holds a machine's guesses plus your verdicts on them,
# which is the half roadmap.yaml cannot hold. Confirming a row writes the
# `discord` field on the idea and the row is then done.
LINKS_PATH = REPO / "thread-links.json"
GEN_PATH = REPO / "bin" / "gen-roadmap.py"
PUBLISH_PATH = REPO / "bin" / "roadmap_publish.py"
# Palette Finder: standalone map of blueprint -> toolset-palette location. Built
# on demand by bin/gen-palette-map.py (the "Refresh palette map" button); never
# part of the wiki build. module-index/ is gitignored, so it may not exist yet.
PALETTE_GEN_PATH = REPO / "bin" / "gen-palette-map.py"
# Release notes + the per-idea environment badge. One module, because both
# answer the same question: which commits have been promoted to the season.
RELNOTES_PATH = REPO / "bin" / "gen-release-notes.py"
PALETTE_MAP_PATH = REPO / "module-index" / "palette_map.json"
SERVER_ENV = REPO / "server.env"
# Published copy of the roadmap inside the generated wiki (docs/). Created by a
# full `nwn-manager wiki` build; Publish to Wiki swaps just its <main> body.
DOCS_ROADMAP = REPO / "docs" / "manual" / "Roadmap.html"
SRC_ROADMAP = REPO / "docs.manual" / "Roadmap.html"
# Standardized commit subject for editor-driven wiki publishes.
PUBLISH_COMMIT_MSG = "Roadmap: publish update via roadmap editor"

# Field order each idea is serialized in. Only `id/title/group/status` are
# required; the rest are emitted only when present.
FIELD_ORDER = ["id", "title", "group", "epic", "status", "hidden",
               "merit_awarded", "type",
               "player", "date", "commit", "docs", "discord", "discord_request",
               "notes", "notes_h", "impl_notes", "impl_notes_h",
               "triage", "dupe_candidates", "dupe_of", "depends_on",
               "design_questions", "manual_steps",
               "uat_credits", "comments"]
# A thread request: written by the form's "Request Discord thread" button,
# read and cleared by nwnbot.
#
# It exists because this process cannot call the bot and never will. The bot
# runs on the Windows host under Task Scheduler and exposes no listener at all;
# this editor makes no outbound HTTP calls at all (it imports urllib.parse and
# nothing else). So the request travels the one channel that already exists:
# nwnbot polls /api/version -- a content hash of roadmap.yaml -- every 30
# seconds, and writing this field moves that hash.
#
#   pending   the editor asked; the bot has not looked yet
#   failed    the bot looked and refused; `reason` is a stable code and
#             `detail` the sentence the form shows
#   missing   the bot found the linked thread gone from Discord (bot-written)
#
# The key is DELETED on success: an idea carrying `discord` and no
# `discord_request` is the normal, settled state. Shape is a flow mapping like
# `discord`: {'state', 'by', 'at'} plus 'reason'/'detail' on a refusal and
# 'replaces' (the dead link) after a re-create.
DISCORD_REQUEST_FIELD = "discord_request"
DISCORD_REQUEST_STATES = ("pending", "failed", "missing")
# `merit_awarded` records that meritdb was really credited for this idea, which
# the status alone cannot: an item ships to test, is paid, and then moves on to
# `deployed` -- and the merit must be granted exactly once. Written only by the
# Award / Revoke buttons in the detail-pane header bar (never by the form, the
# status dropdown, or a board-lane drag) — see award_merit().
MERIT_FLAG = "merit_awarded"
# Internal fields — admin-only, never rendered on the public board. `notes` is
# the player-facing release note; everything here is the builder's own record.
LIST_FIELDS = {"design_questions", "manual_steps", "uat_credits", "comments"}
# Players credited with validating this idea's fix — one merit each, awarded
# independently of who reported it, so several players can appear on one item.
# `awarded: true` is the same kind of idempotence flag as MERIT_FLAG: it records
# that meritdb was really credited, and is written ONLY by the UAT award button.
UAT_FIELD = "uat_credits"
# Append-only per-idea notes: {author, date, text}. A tester has no `edit`, so
# this is how they add information to an item at all -- and append-only is what
# keeps that safe: there is no route that rewrites or deletes an entry, so the
# worst a tester can do to the record is add to it.
#
# NOT wholly internal any more. In practice almost every entry is a message
# nwnbot MIRRORED from the idea's public Discord thread -- the report, the
# screenshots, the back-and-forth -- so the anonymous roadmap view publishes
# exactly those (bin/roadmap_public.py filters on the mirror header written by
# the bot's sync.COMMENT_TEMPLATE). A note typed into the editor has no such
# header and stays private. The wiki page and the in-game sign still render
# none of it.
COMMENTS_FIELD = "comments"
INTERNAL_FIELDS = LIST_FIELDS | {"impl_notes", "impl_notes_h"}
# Fields always rendered as YAML double-quoted scalars.
QUOTED_FIELDS = {"title", "notes", "impl_notes", "date"}
# Workflow states for a manual step. `done` is the only terminal state; only a
# non-done step with blocker=True gates the autopilot (see CLAUDE-autopilot.md).
# `failed` records a check that WAS run and did not pass — it is an *open* state
# everywhere downstream (the wiki, the in-game sign, release notes and
# open_blockers() all test `status == "done"` and negate it), so it is visible
# only inside this editor. See CLAUDE-roadmap.md.
STEP_STATUS = ("open", "wip", "failed", "done")
# Persisted pixel heights of the vertically-resizable text boxes. Each is
# emitted only when the box was resized away from its default.
HEIGHT_KEYS = ("notes_h", "impl_notes_h", "step_h", "question_h", "answer_h")
# Players that aren't real people but are valid credits.
RESERVED_PLAYERS = ["community"]


def load_gen():
    """Import gen-roadmap.py (hyphenated name) to reuse STATUS + validate()."""
    spec = importlib.util.spec_from_file_location("gen_roadmap", GEN_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_publish():
    """Import bin/roadmap_publish.py — the roadmapdb (in-game sign) writer."""
    spec = importlib.util.spec_from_file_location("roadmap_publish", PUBLISH_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_review():
    """Import bin/llm/review_api.py — the LLM change-ledger review panel.

    Optional on purpose: the harness under bin/llm/ is a separate concern, and
    the editor must still start on a checkout where nothing has ever been
    generated. A failure here disables the panel, never the editor.
    """
    try:
        bindir = str(Path(__file__).resolve().parent)
        if bindir not in sys.path:
            sys.path.insert(0, bindir)
        from llm import review_api  # noqa: PLC0415
        return review_api
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] LLM review panel unavailable: {exc}", file=sys.stderr)
        return None


def load_relnotes():
    """Import bin/gen-release-notes.py — release notes + the environment map.

    Optional like load_review(): it shells out to git and reads the sibling
    season repo, and neither is guaranteed on a fresh checkout. A failure here
    costs the badge and the notes panel, never the editor.
    """
    try:
        spec = importlib.util.spec_from_file_location("gen_release_notes",
                                                      RELNOTES_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] release-notes panel unavailable: {exc}", file=sys.stderr)
        return None


GEN = load_gen()
PUB = load_publish()
REVIEW = load_review()
RELNOTES = load_relnotes()
# FIELD_ORDER orders the same names gen-roadmap.py validates against. A field
# added to one and not the other means either a silently unrendered key or a
# spurious "unrecognised field" warning, so say so loudly at startup.
_drift = set(FIELD_ORDER) ^ GEN.IDEA_FIELDS
if _drift:
    print(f"[warn] FIELD_ORDER and gen-roadmap.py IDEA_FIELDS disagree on: "
          f"{sorted(_drift)}", file=sys.stderr)
STATUS = GEN.STATUS  # ordered dict: status -> {label, cls, board, rank}
TYPES = GEN.TYPES    # ordered dict: type -> {label, cls}
sanitize_notes = GEN.sanitize_notes  # whitelist sanitizer for idea `notes`


# --------------------------------------------------------------------------
# roadmap.yaml read / vocab
# --------------------------------------------------------------------------
# PyYAML's pure-Python SafeLoader parses this file in ~2.0 s; libyaml's
# CSafeLoader does the same job in ~0.17 s. A save used to parse twice, which is
# most of where the old 5-6 s save went. Fall back if libyaml isn't compiled in.
try:
    from yaml import CSafeLoader as _YamlLoader
except ImportError:                                  # pragma: no cover
    from yaml import SafeLoader as _YamlLoader

# Parsed-document cache, keyed on the file's identity+mtime+size. Callers mutate
# what they get back (validate_document overlays the posted blocks), so every
# hit hands out a deep copy — the cache holds the pristine parse.
_YAML_CACHE: dict = {"key": None, "doc": None}


def _yaml_key():
    try:
        st = YAML_PATH.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def read_dupes() -> dict:
    """The duplicate-suggestion sidecar, or an empty shell when absent."""
    try:
        with open(DUPES_PATH, encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return {"pairs": [], "missing": True}
    except Exception as e:
        return {"pairs": [], "error": f"{DUPES_PATH.name}: {e}"}
    if not isinstance(doc, dict) or not isinstance(doc.get("pairs"), list):
        return {"pairs": [], "error": f"{DUPES_PATH.name}: not a suggestions file"}
    return doc


def write_dupes(doc: dict) -> None:
    """Replace the sidecar atomically. Verdicts are cheap to redo but annoying
    to lose, and a half-written file would lose all of them at once."""
    tmp = DUPES_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, DUPES_PATH)


def read_yaml() -> dict:
    """Parse roadmap.yaml, reusing the last parse while the file is untouched."""
    key = _yaml_key()
    if key is not None and _YAML_CACHE["key"] == key:
        return copy.deepcopy(_YAML_CACHE["doc"])
    doc = yaml.load(YAML_PATH.read_text(encoding="utf-8"), Loader=_YamlLoader) or {}
    # Re-stat: if the file moved under us mid-read, don't cache a torn parse.
    if key is not None and _yaml_key() == key:
        _YAML_CACHE["key"], _YAML_CACHE["doc"] = key, copy.deepcopy(doc)
    return doc


# --------------------------------------------------------------------------
# Per-idea fingerprints — the basis of the three-way merge
# --------------------------------------------------------------------------
# The whole-file version token below can only answer "did anything change?".
# That made every external edit — Claude touching one unrelated item — invalidate
# the admin's entire in-page session: the conflict banner's only offers were
# "Reload" (lose your edits) or "Force" (lose Claude's). Fingerprinting each idea
# lets a save that touched *different* ids merge cleanly and land silently.
#
# Both sides of the comparison are hashed HERE, in Python, and the browser only
# stores and echoes back the opaque map it was given. Hashing client-side would
# mean reproducing Python's canonical JSON in JS, and any disagreement would make
# every item look changed on both sides — i.e. permanent false conflicts.


def _idea_fingerprint(idea: dict) -> str:
    """Stable hash of one idea's meaningful content.

    Empty values are pruned first so "absent" and "present but empty" hash the
    same — the serializer omits both, so they are not a real difference and must
    not read as an edit.
    """
    pruned = {k: v for k, v in idea.items()
              if not (v is None or v == "" or v == [] or v is False)}
    canon = json.dumps(pruned, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False, default=str)
    return hashlib.sha1(canon.encode("utf-8")).hexdigest()[:16]


def block_fingerprint(value) -> str:
    """Fingerprint of a whole groups/players/epics block, for the same purpose."""
    canon = json.dumps(value or [], sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False, default=str)
    return hashlib.sha1(canon.encode("utf-8")).hexdigest()[:16]


def vocab_fingerprints(data: dict) -> dict:
    """Baseline hashes for the vocab blocks, in the shape the CLIENT holds them.

    Must hash vocab()'s projection, not the raw file blocks: the browser is given
    (and posts back) `{id,title,order}` groups, a merged player roster and
    trimmed epics. Hashing the raw block instead would never match, so every
    save would look like a vocab edit and quietly overwrite an external one.
    """
    v = vocab(data)
    return {k: block_fingerprint(v.get(k) or [])
            for k in ("groups", "players", "epics")}


def fingerprints(ideas) -> dict:
    """{id: fingerprint} for a list of ideas. Ideas with no id are skipped."""
    return {i["id"]: _idea_fingerprint(i) for i in (ideas or []) if i.get("id")}


def changed_ids(base: dict, now) -> set:
    """Ids that differ between a fingerprint baseline and a list of ideas.

    Covers edits (fingerprint moved), additions (id absent from the baseline)
    and deletions (id in the baseline but gone now).
    """
    fps = fingerprints(now)
    return ({i for i, fp in fps.items() if base.get(i) != fp}
            | {i for i in base if i not in fps})


def merge_ideas(base: dict, client_ideas, disk_ideas):
    """Three-way merge of the client's ideas onto what is now on disk.

    Returns (merged_ideas, overlapping_ids). A non-empty overlap means both
    sides edited the same idea and the caller must refuse the write; the merge
    result is meaningless in that case.
    """
    mine = changed_ids(base, client_ideas)
    theirs = changed_ids(base, disk_ideas)
    overlap = sorted(mine & theirs)
    if overlap:
        return None, overlap
    client_by_id = {i["id"]: i for i in client_ideas if i.get("id")}
    deleted = {i for i in mine if i not in client_by_id}
    merged, seen = [], set()
    # Disk order wins for everything that survives, so an external reordering or
    # insertion is preserved rather than being undone by our stale copy.
    for idea in disk_ideas:
        iid = idea.get("id")
        if iid in deleted:
            continue
        if iid in mine:                 # our edit to an item they left alone
            merged.append(client_by_id[iid])
        else:                           # theirs, or untouched by both
            merged.append(idea)
        seen.add(iid)
    # Anything we added (or that they deleted and we still edited) goes in at the
    # position it holds in our copy, so a new idea lands next to its neighbours.
    for pos, idea in enumerate(client_ideas):
        iid = idea.get("id")
        if iid in seen or iid in deleted:
            continue
        at = next((n for n, m in enumerate(merged)
                   if m.get("id") == (client_ideas[pos - 1].get("id")
                                      if pos else None)), None)
        merged.insert(at + 1 if at is not None else len(merged), idea)
        seen.add(iid)
    return merged, []


def yaml_version() -> str:
    """Short content hash of roadmap.yaml — a version token the client rebases
    on. Any external edit (Claude, a hand-edit, another editor tab) changes it,
    which is how we detect a would-be clobber before writing. Missing file =>
    empty token."""
    try:
        return hashlib.sha256(YAML_PATH.read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


def vocab(data: dict) -> dict:
    """Controlled vocabularies for the UI pickers, sourced from the file."""
    ideas = data.get("ideas", []) or []
    groups = [{"id": g["id"], "title": g["title"], "order": g.get("order")}
              for g in data.get("groups", [])]
    # Player picker = the managed roster, unioned with any name an idea already
    # uses (so a stray name is never silently dropped). `community` first.
    roster = [str(p) for p in (data.get("players", []) or [])]
    used = sorted({i["player"] for i in ideas if i.get("player")}, key=str.lower)
    names: list[str] = []
    for n in roster + used:
        if n and n not in names:
            names.append(n)
    players = ([p for p in RESERVED_PLAYERS if p in names]
               + [p for p in names if p not in RESERVED_PLAYERS])
    statuses = [{"id": k, "label": v["label"]} for k, v in STATUS.items()]
    types = [{"id": k, "label": v["label"]} for k, v in TYPES.items()]
    ids = [i.get("id") for i in ideas if i.get("id")]
    # The "Duplicate of" picker. `ids` alone is the id in FILE order, which for
    # ~600 entries is unsearchable by eye -- knowing the exact id was not enough
    # to find it in the list. Sorted, and carrying the title so the picker can
    # be searched by the words the admin actually remembers.
    dupes = sorted(
        ({"id": i["id"], "title": str(i.get("title") or ""),
          "status": i.get("status") or ""} for i in ideas if i.get("id")),
        key=lambda d: d["id"])
    epics = [{"id": e["id"], "title": e.get("title", ""), "group": e.get("group"),
              "status": e.get("status"), "notes": e.get("notes")}
             for e in (data.get("epics", []) or [])]
    return {"groups": groups, "players": players, "statuses": statuses,
            "types": types, "ids": ids, "dupes": dupes, "epics": epics,
            # A new idea's `date:` defaults to this. It has to be the REALM's
            # today (server.env TZ), not the browser's: the editor is reachable
            # through the Cloudflare Tunnel, so a tester's clock can be a day
            # off from the one every other date in this file was stamped in.
            "today": server_today()}


# --------------------------------------------------------------------------
# The public projection — what an anonymous visitor is served
# --------------------------------------------------------------------------
# The document itself lives in bin/roadmap_public.py (importable, so the
# self-test can assert it without a server). Only the caching is here.
_public_lock = threading.Lock()
_public_cache: dict = {"version": None, "body": None}


def public_payload(user) -> dict:
    """/api/public-data, cached against roadmap.yaml's version token.

    Anonymous traffic arrives from the open internet, and rebuilding the
    projection means re-running publishable() and re-projecting ~600 items per
    request. The document is identical for every anonymous viewer, so it is
    built once per edit of roadmap.yaml and copied thereafter -- the same
    trick environment_map() plays against HEAD.

    `me` is stamped per request rather than cached with the body: it is the
    only part that differs between callers.
    """
    version = yaml_version()
    with _public_lock:
        if _public_cache["version"] != version or _public_cache["body"] is None:
            _public_cache["body"] = PUBLIC.public_payload(
                read_yaml(), version, {}, gen=GEN)
            _public_cache["version"] = version
        body = _public_cache["body"]
    # Shallow copy is enough and is the point: `ideas` and `vocab` are never
    # mutated downstream (this route has no writer), so one build is shared by
    # every reader and only the small envelope is per-request.
    out = dict(body)
    out["me"] = user.public()
    return out


# --------------------------------------------------------------------------
# In-game merit database (read-only)
# --------------------------------------------------------------------------
# The live NWN server keeps merit totals + redemption requests in a campaign
# SQLite DB ("meritdb"). We read it strictly read-only to surface real in-game
# numbers next to the YAML-derived merit estimate. Earned merit is NOT stored;
# it is computed from the raw counters at these rates (mirrors merit_db.nss):
MERIT_RATE_BUG = 1       # Defect
MERIT_RATE_FEATURE = 2   # Enhancement
MERIT_RATE_EXPLOIT = 3   # Exploit
MERIT_RATE_UAT = 1       # one UAT / validation credit (not tied to idea type)


# The in-game "Recent Updates" sign DB (roadmapdb) is written by
# bin/roadmap_publish.py, which lives outside this file so the nightly wiki
# refresh can push the sign without starting a web server. Re-exported here
# because Publish to Wiki & DB calls it — and because nwn_home_dir() decides
# which SEASON's campaign DBs the editor touches, meritdb included.
SHIPPED_STATUSES = PUB.SHIPPED_STATUSES
# roadmap_auth.py keeps its own copy of this set so it stays importable without
# loading gen-roadmap.py (the CLI and the self-test have no use for it). The two
# drifting apart would silently widen or narrow what a DM may promote, so say so
# at startup rather than discover it from a permissions bug.
if set(SHIPPED_STATUSES) != set(AUTH.SHIPPED_STATUSES):
    print(f"[warn] SHIPPED_STATUSES disagree: roadmap_publish={sorted(SHIPPED_STATUSES)} "
          f"roadmap_auth={sorted(AUTH.SHIPPED_STATUSES)}", file=sys.stderr)
nwn_home_dir = PUB.nwn_home_dir
recent_db_path = PUB.recent_db_path
html_to_plain = PUB.html_to_plain
sync_recent_updates_db = PUB.sync_recent_updates_db


# The meritdb access layer and the roadmap-name -> meritdb bridge live in
# bin/roadmap_merit.py so bin/roadmap-users.py can use the SAME resolver when it
# binds an account to a player name. A binding this editor's award path cannot
# resolve is a tester who works for weeks and then cannot be paid, so there is
# one implementation of the rule, not two. Re-exported under the names this file
# already uses.
SHARED_DB_DIR = MERIT.SHARED_DB_DIR
merit_db_path = MERIT.merit_db_path
merit_db_problem = MERIT.merit_db_problem
_merit_text = MERIT.merit_text
_merit_connect = MERIT.merit_connect
_has_uat_column = MERIT.has_uat_column
_has_note_column = MERIT.has_note_column
_row_uat = MERIT.row_uat
_name_candidates = MERIT.name_candidates
_resolve_player_row = MERIT.resolve_player_row


def merit_for_player(roadmap_name: str) -> dict:
    """Read-only in-game merit snapshot + spend history for one roadmap name."""
    con = _merit_connect()
    if con is None:
        return {"available": False,
                "reason": f"meritdb not found at {merit_db_path()}"}
    try:
        row = _resolve_player_row(con, roadmap_name)
        if row is None:
            return {"available": True, "matched": False,
                    "query": roadmap_name}
        bugs = row["bugs"] or 0
        exploits = row["exploits"] or 0
        features = row["features"] or 0
        uat = _row_uat(row)
        spent = row["merit_spent"] or 0
        earned = (bugs * MERIT_RATE_BUG + features * MERIT_RATE_FEATURE
                  + exploits * MERIT_RATE_EXPLOIT + uat * MERIT_RATE_UAT)
        # `note` is what the player asked for in their own words (the graffiti
        # reward's chosen appearance, for one). Optional: meritdb is shared
        # across seasons, so a realm that has not loaded the migration yet
        # still has the old table.
        note_col = ", COALESCE(note,'') AS note" if _has_note_column(con) else ""
        txns = [dict(r) for r in con.execute(
            "SELECT reward_label, reward_id, item_tag, cost, status, "
            "requested_at, resolved_at, needs_dm" + note_col + " FROM redemptions "
            "WHERE cdkey = ? ORDER BY id DESC",
            (row["cdkey"],)).fetchall()]
        return {
            "available": True, "matched": True,
            "matched_name": row["name"], "last_login": row["last_login"],
            "bugs": bugs, "exploits": exploits, "features": features,
            "uat": uat,
            "earned": earned, "spent": spent, "balance": earned - spent,
            "transactions": txns,
        }
    finally:
        con.close()


def pending_requests() -> dict:
    """Open DM-delivery merit requests (status='pending' AND needs_dm=1)."""
    con = _merit_connect()
    if con is None:
        return {"available": False, "count": 0, "rows": [],
                "reason": f"meritdb not found at {merit_db_path()}"}
    try:
        note_col = ", COALESCE(note,'') AS note" if _has_note_column(con) else ""
        rows = [dict(r) for r in con.execute(
            "SELECT id, player_name, reward_label, cost, needs_dm, "
            "requested_at" + note_col + " FROM redemptions "
            "WHERE status = 'pending' AND needs_dm = 1 "
            "ORDER BY requested_at").fetchall()]
        return {"available": True, "count": len(rows), "rows": rows}
    finally:
        con.close()


# --------------------------------------------------------------------------
# In-game merit database (write) — the Award / Revoke buttons
# --------------------------------------------------------------------------
# In-game, a DM's EmoteWand awards merit by bumping ONE counter column and
# writing one merit_ledger row (merit_award_bug/exp/ftr.nss). The editor's
# "Award merit" button does exactly the same thing, so the two paths stay
# indistinguishable in the ledger apart from the "(roadmap:<id>)" suffix.
#
# Which column an idea pays into is decided solely by its `type`.
MERIT_COLUMN = {"Defect": "bugs", "Enhancement": "features",
                "Exploit": "exploits"}
MERIT_POINTS = {"Defect": MERIT_RATE_BUG, "Enhancement": MERIT_RATE_FEATURE,
                "Exploit": MERIT_RATE_EXPLOIT}
# Ledger wording, matching the in-game award scripts verbatim.
MERIT_REASON = {"Defect": "defect report",
                "Enhancement": "feature implementation",
                "Exploit": "exploit report"}
# A UAT credit pays whoever helped VALIDATE the fix. It is independent of the
# idea's type (and of who reported it), so it has its own column, its own flat
# rate, and its own ledger wording — matching merit_award_uat.nss in game.
UAT_COLUMN = "uat"
UAT_REASON = "UAT validation"
# Roadmap player name -> meritdb cdkey, for names the fuzzy matcher can't reach
# ("Piskan (Alec Cain)" vs the DB's "Alek Cain"). Written when you pick a player
# by hand in the award dialog, so the same name resolves silently next time.
MERIT_ALIAS_PATH = MERIT.MERIT_ALIAS_PATH
read_merit_aliases = MERIT.read_merit_aliases
write_merit_alias = MERIT.write_merit_alias


def merit_players() -> dict:
    """Every meritdb player, most recently seen first — the award-dialog picker."""
    con = _merit_connect()
    if con is None:
        return {"available": False, "rows": [],
                "reason": f"meritdb not found at {merit_db_path()}"}
    try:
        uat_col = ", uat" if _has_uat_column(con) else ""
        rows = [dict(r) for r in con.execute(
            "SELECT cdkey, name, last_login, bugs, exploits, features, "
            f"merit_spent{uat_col} FROM players ORDER BY last_login DESC").fetchall()]
        for r in rows:
            r.setdefault("uat", 0)
            r["earned"] = ((r["bugs"] or 0) * MERIT_RATE_BUG
                           + (r["features"] or 0) * MERIT_RATE_FEATURE
                           + (r["exploits"] or 0) * MERIT_RATE_EXPLOIT
                           + (r["uat"] or 0) * MERIT_RATE_UAT)
            r["balance"] = r["earned"] - (r["merit_spent"] or 0)
        return {"available": True, "rows": rows}
    finally:
        con.close()


def _earned(row) -> int:
    return ((row["bugs"] or 0) * MERIT_RATE_BUG
            + (row["features"] or 0) * MERIT_RATE_FEATURE
            + (row["exploits"] or 0) * MERIT_RATE_EXPLOIT
            + _row_uat(row) * MERIT_RATE_UAT)


def award_merit(roadmap_name: str, idea_type: str, idea_id: str,
                cdkey: str = "", revoke: bool = False,
                kind: str = "submit") -> dict:
    """Credit (or take back) one idea's merit in the live meritdb.

    One BEGIN IMMEDIATE transaction: resolve the player row, move the counter,
    re-read it to prove the move landed, then write the ledger row. Anything
    that doesn't check out rolls the whole thing back and returns ok=False, so
    the caller can leave the roadmap status alone.

    Never INSERTs a players row: in-game rows are created on login only
    (Merit_RecordLogin), and inventing one here would mint merit for a cdkey
    that may not exist. An unmatched name is an error, not a new player.
    """
    if kind == "uat":
        col, points, reason = UAT_COLUMN, MERIT_RATE_UAT, UAT_REASON
    else:
        col = MERIT_COLUMN.get(idea_type)
        if not col:
            return {"ok": False,
                    "reason": f"idea type {idea_type or '(none)'} carries no merit value"}
        points, reason = MERIT_POINTS[idea_type], MERIT_REASON[idea_type]
    db = merit_db_path()
    if not db.exists():
        return {"ok": False, "reason": f"meritdb not found at {db}"}
    step = -1 if revoke else 1
    verb = "revoke" if revoke else "award"
    try:
        # The live server holds this file open, hence the busy timeout.
        con = sqlite3.connect(str(db), timeout=10.0)
    except sqlite3.Error as e:
        return {"ok": False, "reason": f"cannot open meritdb: {e}"}
    con.text_factory = _merit_text
    con.row_factory = sqlite3.Row
    con.isolation_level = None      # we drive the transaction by hand
    try:
        con.execute("BEGIN IMMEDIATE")
        if kind == "uat" and not _has_uat_column(con):
            return {"ok": False,
                    "reason": "meritdb has no `uat` column yet — it is added by "
                              "Merit_InitDb() at module load, so repack and let "
                              "the server reboot before awarding UAT merit"}
        row = None
        if cdkey:
            row = con.execute("SELECT * FROM players WHERE cdkey = ?",
                              (cdkey,)).fetchone()
            if row is None:
                return {"ok": False, "matched": False,
                        "reason": f"no meritdb player with cdkey {cdkey}"}
        else:
            alias = read_merit_aliases().get(roadmap_name)
            if alias:
                row = con.execute("SELECT * FROM players WHERE cdkey = ?",
                                  (alias,)).fetchone()
            if row is None:
                row = _resolve_player_row(con, roadmap_name)
        if row is None:
            return {"ok": False, "matched": False,
                    "reason": f"no meritdb player matched "
                              f"'{roadmap_name or '(no submitter)'}'"}
        key, name = row["cdkey"], row["name"]
        before = row[col] or 0
        if revoke and before <= 0:
            return {"ok": False,
                    "reason": f"{name} has no {col} left to take back"}
        cur = con.execute(f"UPDATE players SET {col} = {col} + ? WHERE cdkey = ?",
                          (step, key))
        if cur.rowcount != 1:
            return {"ok": False,
                    "reason": f"merit update touched {cur.rowcount} rows, expected 1"}
        after = con.execute("SELECT * FROM players WHERE cdkey = ?",
                            (key,)).fetchone()
        # Prove the counter really moved before we claim it did.
        if after is None or (after[col] or 0) != before + step:
            return {"ok": False,
                    "reason": f"merit counter did not move ({col}: {before} -> "
                              f"{after[col] if after else 'gone'})"}
        balance = _earned(after) - (after["merit_spent"] or 0)
        con.execute(
            "INSERT INTO merit_ledger (cdkey, player_name, delta, balance_after, "
            "reason, redemption_id) VALUES (?, ?, ?, ?, ?, 0)",
            (key, name, step * points, balance,
             f"{verb}: {reason} (roadmap:{idea_id})"))
        con.execute("COMMIT")
        return {"ok": True, "matched": True, "cdkey": key, "matched_name": name,
                "points": points, "delta": step * points, "column": col,
                "balance": balance,
                "message": (f"{'Revoked' if revoke else 'Awarded'} {points} merit "
                            f"{'from' if revoke else 'to'} {name} "
                            f"({idea_type}); balance now {balance}.")}
    except sqlite3.Error as e:
        return {"ok": False, "reason": f"meritdb error: {e}"}
    finally:
        # Any early return above left the transaction open — undo it.
        try:
            if con.in_transaction:
                con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        con.close()


# --------------------------------------------------------------------------
# Comment-preserving write of the `ideas:` block
# --------------------------------------------------------------------------
ITEM_START = re.compile(r"^\s*-\s+id:\s*(\S+)")


def split_head_and_prefixes(text: str):
    """Return (head_text, {id: [prefix lines]}, [trailing lines]).

    head_text is everything up to and including the `ideas:` line, kept
    verbatim. Per-item prefixes are the comment/blank lines that precede each
    `- id:` item; trailing lines are comment/blank lines after the last item.
    """
    lines = text.splitlines()
    idx = next(i for i, ln in enumerate(lines) if re.match(r"^ideas:\s*$", ln))
    head = "\n".join(lines[: idx + 1]) + "\n"

    prefixes: dict[str, list[str]] = {}
    pending: list[str] = []
    last_id: str | None = None
    for ln in lines[idx + 1:]:
        m = ITEM_START.match(ln)
        if m:
            last_id = m.group(1)
            prefixes[last_id] = pending
            pending = []
        elif ln.strip() == "" or ln.lstrip().startswith("#"):
            pending.append(ln)
        # else: a body continuation line (title:, group:, ...) — skip; the body
        # is regenerated from the edited data, not preserved verbatim.
    trailing = pending
    return head, prefixes, trailing


def dquote(s: str) -> str:
    # notes now holds rich-text HTML that may span multiple lines; escape
    # newlines/tabs too so it stays a valid single-line double-quoted scalar.
    s = (s.replace("\\", "\\\\").replace('"', '\\"')
          .replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t"))
    return '"' + s + '"'


# Text that YAML would read back as something other than a string. A git hash
# that happens to be all digits ("45167215955") round-trips as an int, and the
# whole toolchain then treats a number as a commit ref — the editor threw
# mid-render on exactly that. Quote these so a string stays a string.
_NUMERICISH_RE = re.compile(r"[-+]?(\d[\d_]*)(\.\d*)?([eE][-+]?\d+)?$")
_YAML_WORDS = {"true", "false", "yes", "no", "on", "off", "null", "~"}


def looks_non_string(s: str) -> bool:
    return bool(_NUMERICISH_RE.match(s)) or s.lower() in _YAML_WORDS


def emit_scalar(field: str, value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    s = str(value)
    if field in QUOTED_FIELDS:
        return dquote(s)
    # Only for fields that are conceptually text. The genuinely numeric fields
    # (the *_h heights) must stay bare or they fail validation on reload.
    if field not in HEIGHT_KEYS and looks_non_string(s):
        return dquote(s)
    if field == "player" and not re.fullmatch(r"[A-Za-z0-9_]+", s):
        return dquote(s)
    return s


def _emit_heights(item: dict, keys) -> list[str]:
    """Emit the persisted textarea heights present on a hand-off sub-item."""
    out = []
    for key in keys:
        val = item.get(key)
        if isinstance(val, int) and val > 0:
            out.append(f"        {key}: {val}")
    return out


def normalize_step(item) -> dict:
    """Coerce one manual_steps entry to the canonical mapping form.

    The field was originally a plain list of strings. Those still parse, and
    upgrade to {step, status: open} on the next save — so old YAML written by
    hand (or by an older autopilot run) keeps working with no migration pass.
    """
    if not isinstance(item, dict):
        return {"step": str(item), "status": "open", "blocker": False,
                "kind": GEN.DEFAULT_STEP_KIND}
    kind = item.get("kind")
    out = {
        "step": str(item.get("step", "")),
        "status": item.get("status", "open"),
        "kind": kind if kind in GEN.STEP_KINDS else GEN.DEFAULT_STEP_KIND,
        "blocker": bool(item.get("blocker", False)),
    }
    # `tester` says what it TAKES to run the check ("a wizard past 40");
    # `claimed_by` / `tested_by` say who actually did, and are stamped by the
    # server from the caller's bound player name -- never taken from a form.
    for key in ("tester", "claimed_by", "result", "tested_by", "tested_on"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()
    if isinstance(item.get("step_h"), int):
        out["step_h"] = item["step_h"]
    return out


def normalize_steps(val) -> list:
    return [normalize_step(s) for s in val] if isinstance(val, list) else val


def normalize_uat_credit(item) -> dict:
    """One uat_credits entry in stored form. A bare string is the shorthand."""
    if isinstance(item, str):
        item = {"player": item}
    return {"player": str(item.get("player", "")).strip(),
            "awarded": bool(item.get("awarded", False)),
            "date": str(item.get("date") or "").strip()}


def normalize_uat_credits(val) -> list:
    return ([normalize_uat_credit(c) for c in val]
            if isinstance(val, list) else val)


def normalize_comment(item) -> dict:
    """One `comments` entry in stored form. A bare string is the shorthand.

    `author` and `date` are stamped by the server when the comment is appended
    (see _comment_write); nothing in the browser can choose them.
    """
    if isinstance(item, str):
        item = {"text": item}
    return {"author": str(item.get("author", "")).strip(),
            "date": str(item.get("date") or "").strip(),
            "text": str(item.get("text", "")).strip()}


def normalize_comments(val) -> list:
    return [normalize_comment(c) for c in val] if isinstance(val, list) else val


def emit_list_field(field: str, val: list) -> list[str]:
    """Emit an internal list field as a YAML block sequence under `field:`.

    manual_steps is a list of {step, status, kind, blocker} mappings (plus
    `tester` on UAT steps); design_questions a list of {question, status,
    answer}; uat_credits a list of {player, awarded, date}. They carry optional
    `*_h` textarea heights. All are internal (never rendered on the public
    board) — see CLAUDE-roadmap.md.
    """
    lines = [f"    {field}:"]
    for item in val:
        if field == UAT_FIELD:
            item = normalize_uat_credit(item)
            lines.append(f'      - player: {dquote(item["player"])}')
            if item["awarded"]:
                lines.append("        awarded: true")
            if item.get("date"):
                lines.append(f'        date: {dquote(item["date"])}')
            continue
        if field == "manual_steps":
            item = normalize_step(item)
            lines.append(f'      - step: {dquote(item["step"])}')
            lines.append(f'        status: {item["status"]}')
            lines.append(f'        kind: {item["kind"]}')
            if item.get("tester"):
                lines.append(f'        tester: {dquote(item["tester"])}')
            if item["blocker"]:
                lines.append("        blocker: true")
            # The tester's half of the step. Each is emitted only when set, so
            # a step nobody has touched serializes exactly as it did before
            # these fields existed (the no-op-save invariant).
            for key in ("claimed_by", "result", "tested_by", "tested_on"):
                if item.get(key):
                    lines.append(f'        {key}: {dquote(item[key])}')
            lines.extend(_emit_heights(item, ("step_h",)))
            continue
        if field == COMMENTS_FIELD:
            item = normalize_comment(item)
            lines.append(f'      - author: {dquote(item["author"])}')
            lines.append(f'        date: {dquote(item["date"])}')
            lines.append(f'        text: {dquote(item["text"])}')
            continue
        lines.append(f'      - question: {dquote(str(item.get("question", "")))}')
        lines.append(f'        status: {item.get("status", "open")}')
        answer = item.get("answer")
        lines.append("        answer: null" if answer in (None, "")
                     else f"        answer: {dquote(str(answer))}")
        lines.extend(_emit_heights(item, ("question_h", "answer_h")))
    return lines


def emit_unknown(field: str, value) -> list[str]:
    """Emit a field the editor doesn't model, as faithfully as we can.

    The idea body is regenerated from the edited data rather than preserved
    verbatim, so a key outside FIELD_ORDER used to be dropped in silence — that
    is how three ideas' `fix:` text would have been lost on the next GUI save.
    Nothing renders these (gen-roadmap.py warns about them), but a save must
    never delete data it merely failed to recognise.
    """
    if isinstance(value, (list, dict)):
        dumped = yaml.safe_dump(value, default_flow_style=True, width=10 ** 6,
                                allow_unicode=True, sort_keys=False).strip()
        return [f"    {field}: {dumped}"]
    if value is None:
        return [f"    {field}: null"]
    if isinstance(value, bool):
        return [f"    {field}: {'true' if value else 'false'}"]
    if isinstance(value, (int, float)):
        return [f"    {field}: {value}"]
    return [f"    {field}: {dquote(str(value))}"]


def serialize_ideas(ideas: list[dict], prefixes: dict, trailing: list[str]) -> str:
    out: list[str] = []
    for idea in ideas:
        iid = idea.get("id", "")
        for pre in prefixes.get(iid, []):
            out.append(pre)
        first = True
        for field in FIELD_ORDER:
            val = idea.get(field)
            if val is None or val == "" or val == [] or val is False:
                continue
            if field in LIST_FIELDS:
                # id is always emitted first, so a list field is never the
                # `- ` line; assert that rather than silently mis-indenting.
                if first:
                    raise ValueError(f"'{iid}': {field} cannot be the first field")
                out.extend(emit_list_field(field, val))
                continue
            scalar = emit_scalar(field, val)
            if first:
                out.append(f"  - {field}: {scalar}")
                first = False
            else:
                out.append(f"    {field}: {scalar}")
        # Carry through anything the editor doesn't model, in its original order,
        # after the known fields.
        for field in idea:
            if field not in FIELD_ORDER:
                out.extend(emit_unknown(field, idea[field]))
    out.extend(trailing)
    return "\n".join(out).rstrip("\n") + "\n"


TOP_KEY = re.compile(r"^[A-Za-z_][\w-]*:")


def replace_block(text: str, key: str, new_body: str) -> str:
    """Replace a top-level `key:` block's body, preserving everything else.

    Spans from the `key:` line to the next top-level key (or EOF). Trailing
    blank/comment lines inside the span belong to the *next* section's header,
    so they are kept; only the data rows are swapped for `new_body`.
    """
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines)
                 if re.match(rf"^{re.escape(key)}:\s*$", ln))
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if TOP_KEY.match(lines[j]):
            end = j
            break
    tail = end
    while tail - 1 > start and (lines[tail - 1].strip() == ""
                                or lines[tail - 1].lstrip().startswith("#")):
        tail -= 1
    new_lines = lines[:start + 1] + new_body.splitlines() + lines[tail:]
    return "\n".join(new_lines) + ("\n" if text.endswith("\n") else "")


def serialize_groups(groups: list[dict]) -> str:
    out: list[str] = []
    for g in groups:
        out.append(f"  - id: {g['id']}")
        out.append(f'    title: {dquote(str(g.get("title", "")))}')
        if g.get("order") not in (None, ""):
            out.append(f"    order: {g['order']}")
    return "\n".join(out)


def serialize_epics(epics: list[dict]) -> str:
    """Emit the `epics:` block — umbrella items that ideas hang off via `epic:`."""
    out: list[str] = []
    for e in epics:
        out.append(f"  - id: {e['id']}")
        out.append(f'    title: {dquote(str(e.get("title", "")))}')
        out.append(f"    group: {e.get('group', '')}")
        if str(e.get("status") or "").strip():
            out.append(f"    status: {e['status']}")
        if str(e.get("notes") or "").strip():
            out.append(f'    notes: {dquote(str(e["notes"]))}')
    return "\n".join(out)


def ensure_block(text: str, key: str, before: str) -> str:
    """Guarantee a top-level `key:` exists, inserting an empty one if it doesn't.

    replace_block() assumes the key is already in the file; `epics:` is new, so a
    roadmap.yaml written before this feature has no such line. Insert it just
    above `before:` (with a blank line) so the file keeps its section rhythm.
    """
    if re.search(rf"^{re.escape(key)}:\s*$", text, re.M):
        return text
    lines = text.splitlines()
    idx = next(i for i, ln in enumerate(lines)
               if re.match(rf"^{re.escape(before)}:\s*$", ln))
    # Attach above any comment block that introduces `before:`.
    while idx > 0 and (lines[idx - 1].strip() == ""
                       or lines[idx - 1].lstrip().startswith("#")):
        idx -= 1
    lines[idx:idx] = [f"{key}:", ""]
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def serialize_players(players: list[str]) -> str:
    out: list[str] = []
    for p in players:
        s = str(p)
        # Bare scalar is fine for plain names (incl. internal spaces); quote
        # only when YAML would otherwise mis-parse it.
        bare = re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_ ]*", s)
        out.append(f"  - {s}" if bare else f"  - {dquote(s)}")
    return "\n".join(out)


def replace_ideas_block(text: str, ideas: list[dict]) -> str:
    """Rewrite the ideas block in `text` (it is the last top-level key)."""
    head, prefixes, trailing = split_head_and_prefixes(text)
    return head + serialize_ideas(ideas, prefixes, trailing)


# Serializes every writer of roadmap.yaml: this server's request threads and
# bin/roadmap-apply-patch.py alike. Without it there is a multi-second window
# between the read that a merge is computed from and the os.replace() that
# commits it, and an external write landing inside that window is lost with no
# error anywhere.
LOCK_PATH = REPO / ".roadmap.yaml.lock"


@contextlib.contextmanager
def yaml_lock(timeout: float = 15.0):
    """Exclusive advisory lock on roadmap.yaml, held across read→merge→write."""
    deadline = time.monotonic() + timeout
    fh = open(LOCK_PATH, "a+")
    try:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"another process has held {LOCK_PATH.name} for "
                        f"{timeout:g}s")
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


# The audit entry the current request is writing under, so write_document()
# can hang a per-field diff off it without every handler having to thread an id
# through. Thread-local because ThreadingHTTPServer gives each request its own
# thread; armed by Handler._audit_write() and cleared at the top of do_POST, so
# a reused thread can never attribute a diff to the previous request. Unarmed
# outside the server (roadmap-apply-patch.py, roadmap-lint.py), where the whole
# hook is a no-op.
_audit_ctx = threading.local()


def arm_audit_diff(audit_id: int | None, ts: int | None = None) -> None:
    _audit_ctx.audit_id = audit_id or 0
    _audit_ctx.ts = int(ts if ts is not None else time.time())


def _record_audit_diff(before_ideas, after_ideas) -> None:
    """Store the field-level diff of the write that just landed. Never raises."""
    audit_id = getattr(_audit_ctx, "audit_id", 0)
    if not audit_id:
        return
    try:
        rows = idea_field_diff(before_ideas, after_ideas)
        if rows:
            AUTH.audit_diff(auth_db(), audit_id,
                            getattr(_audit_ctx, "ts", None) or int(time.time()), rows)
    except Exception:
        # Same contract as AUTH.audit(): a lost diff is bad, failing the write
        # it was describing is worse. The write has already landed by now.
        pass


def write_document(ideas: list[dict], groups: list[dict] | None = None,
                   players: list[str] | None = None,
                   epics: list[dict] | None = None) -> None:
    """Rewrite the ideas block, plus groups/players/epics when supplied; everything
    else (meta/redemption/housing and all comments) is preserved verbatim."""
    # Pre-image for the audit diff, taken under the caller's yaml_lock. Only
    # read when a request armed the context: one extra parse on an audited
    # write (a save already does several), none at all from the CLI.
    pre_ideas = (read_yaml().get("ideas") or []
                 if getattr(_audit_ctx, "audit_id", 0) else None)
    text = YAML_PATH.read_text(encoding="utf-8")
    if groups is not None:
        text = replace_block(text, "groups", serialize_groups(groups))
    if players is not None:
        text = replace_block(text, "players", serialize_players(players))
    if epics is not None:
        # Only materialize the block once there is something to put in it, so an
        # unchanged save on a file that predates epics stays a byte-for-byte no-op.
        if epics or re.search(r"^epics:\s*$", text, re.M):
            text = ensure_block(text, "epics", before="ideas")
            text = replace_block(text, "epics", serialize_epics(epics))
    new_text = replace_ideas_block(text, ideas)
    # Same directory as the target: os.replace() is only atomic within a
    # filesystem, and a tmp dir elsewhere fails outright across devices.
    fd, tmp = tempfile.mkstemp(dir=str(YAML_PATH.parent), prefix=".roadmap.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_text)
        os.replace(tmp, YAML_PATH)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    if pre_ideas is not None:
        _record_audit_diff(pre_ideas, ideas)


def over_long_titles(ideas) -> list[tuple[str, int]]:
    """[(id, length)] for every idea whose title is over MAX_TITLE_LEN."""
    out: list[tuple[str, int]] = []
    for idea in ideas or []:
        title = str(idea.get("title") or "")
        if len(title) > MAX_TITLE_LEN:
            out.append((idea.get("id", "?"), len(title)))
    return out


def validate_title_lengths(posted, disk) -> list[str]:
    """Refuse a NEW or CHANGED title over MAX_TITLE_LEN, grandfathering the rest.

    The cap cannot be applied retroactively. Validation here is whole-file — one
    bad item blocks every save, including saves of items nobody touched — and 41
    of the titles already in roadmap.yaml predate the cap (the longest runs to
    182 characters). An unconditional check would therefore lock the admin out
    of the editor entirely, which is the exact failure bin/roadmap-lint.py
    exists to prevent.

    So the rule is "you cannot write one", not "you cannot have one": an
    untouched over-length title saves exactly as before, and editing one at all
    forces it under the cap.

    Sweeping the old ones would mostly be busywork in any case. A thread name is
    fixed when the thread is created and nwnbot has no rename action, so of the
    41, the 7 that already have a thread cannot benefit and the 26 that are
    shipped without one never will. Only an item that is still open and has no
    thread yet gains anything from being trimmed.
    """
    was = {i.get("id"): str(i.get("title") or "") for i in (disk or [])
           if isinstance(i, dict)}
    errs: list[str] = []
    for idea in posted or []:
        if not isinstance(idea, dict):
            continue
        iid = idea.get("id", "?")
        title = str(idea.get("title") or "")
        if len(title) <= MAX_TITLE_LEN or title == was.get(iid):
            continue
        errs.append(
            f"'{iid}': the title is {len(title)} characters; the limit is "
            f"{MAX_TITLE_LEN}, because it becomes the name of the idea's "
            f"Discord forum thread and Discord refuses a longer one — the bot "
            f"would have to cut it short, and a thread name can never be "
            f"changed afterwards. Trim {len(title) - MAX_TITLE_LEN} "
            f"character(s) — the detail belongs in the notes.")
    return errs


def validate_internal_fields(ideas) -> list[str]:
    """Shape checks for the admin-only design_questions / manual_steps fields."""
    errs: list[str] = []
    for idea in ideas or []:
        iid = idea.get("id", "?")
        steps = idea.get("manual_steps")
        if steps is not None:
            if not isinstance(steps, list):
                errs.append(f"'{iid}': manual_steps must be a list")
            else:
                for s in steps:
                    # A bare string is the legacy form — valid, upgraded on save.
                    if isinstance(s, str):
                        if not s.strip():
                            errs.append(f"'{iid}': manual_steps entries must be "
                                        f"non-empty")
                        continue
                    if not isinstance(s, dict) or not str(s.get("step", "")).strip():
                        errs.append(f"'{iid}': each manual_step needs a 'step'")
                    elif s.get("status") not in STEP_STATUS:
                        errs.append(f"'{iid}': manual_step status must be "
                                    f"{'|'.join(STEP_STATUS)}, got "
                                    f"{s.get('status')!r}")
                    elif not isinstance(s.get("blocker", False), bool):
                        errs.append(f"'{iid}': manual_step blocker must be "
                                    f"true/false")
                    elif s.get("kind") is not None \
                            and s["kind"] not in GEN.STEP_KINDS:
                        errs.append(f"'{iid}': manual_step kind must be "
                                    f"{'|'.join(GEN.STEP_KINDS)}, got "
                                    f"{s['kind']!r}")
                    elif s.get("tester") is not None \
                            and not isinstance(s["tester"], str):
                        errs.append(f"'{iid}': manual_step tester must be text")
                    else:
                        for key in ("claimed_by", "result", "tested_by"):
                            if s.get(key) is not None and not isinstance(s[key], str):
                                errs.append(f"'{iid}': manual_step {key} must "
                                            f"be text")
                        on = str(s.get("tested_on") or "").strip()
                        if on and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", on):
                            errs.append(f"'{iid}': manual_step tested_on must "
                                        f"be YYYY-MM-DD, got {on!r}")
        credits = idea.get(UAT_FIELD)
        if credits is not None:
            if not isinstance(credits, list):
                errs.append(f"'{iid}': {UAT_FIELD} must be a list")
            else:
                seen_players = set()
                for c in credits:
                    if isinstance(c, str):      # bare-name shorthand
                        c = {"player": c}
                    if not isinstance(c, dict) or not str(c.get("player", "")).strip():
                        errs.append(f"'{iid}': each {UAT_FIELD} entry needs a "
                                    f"'player'")
                        continue
                    if not isinstance(c.get("awarded", False), bool):
                        errs.append(f"'{iid}': {UAT_FIELD} awarded must be "
                                    f"true/false, got {c.get('awarded')!r}")
                    date = str(c.get("date") or "").strip()
                    if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                        errs.append(f"'{iid}': {UAT_FIELD} date must be "
                                    f"YYYY-MM-DD, got {date!r}")
                    # One credit per player per idea — merit is paid per entry,
                    # so a duplicate name is a double payment waiting to happen.
                    name = str(c["player"]).strip().lower()
                    if name in seen_players:
                        errs.append(f"'{iid}': {UAT_FIELD} lists "
                                    f"'{c['player']}' more than once")
                    seen_players.add(name)
        comments = idea.get(COMMENTS_FIELD)
        if comments is not None:
            if not isinstance(comments, list):
                errs.append(f"'{iid}': {COMMENTS_FIELD} must be a list")
            else:
                for c in comments:
                    if isinstance(c, str):      # bare-text shorthand
                        c = {"text": c}
                    if not isinstance(c, dict) or not str(c.get("text", "")).strip():
                        errs.append(f"'{iid}': each {COMMENTS_FIELD} entry "
                                    f"needs a 'text'")
                        continue
                    if not str(c.get("author", "")).strip():
                        errs.append(f"'{iid}': each {COMMENTS_FIELD} entry "
                                    f"needs an 'author'")
                    date = str(c.get("date") or "").strip()
                    if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                        errs.append(f"'{iid}': {COMMENTS_FIELD} date must be "
                                    f"YYYY-MM-DD, got {date!r}")
        if not isinstance(idea.get(MERIT_FLAG, False), bool):
            errs.append(f"'{iid}': {MERIT_FLAG} must be true/false, got "
                        f"{idea.get(MERIT_FLAG)!r}")
        qs = idea.get("design_questions")
        if qs is not None:
            if not isinstance(qs, list):
                errs.append(f"'{iid}': design_questions must be a list")
            else:
                for q in qs:
                    if not isinstance(q, dict) or not str(q.get("question", "")).strip():
                        errs.append(f"'{iid}': each design_question needs a 'question'")
                    elif q.get("status") not in ("open", "answered"):
                        errs.append(f"'{iid}': design_question status must be "
                                    f"open|answered, got {q.get('status')!r}")
        # A design-blocked item must say what it's blocked on, or nothing can
        # ever unblock it — the autopilot resume gate reads these.
        if idea.get("status") == "design":
            if not any(isinstance(q, dict) and q.get("status") == "open"
                       for q in (qs or [])):
                errs.append(f"'{iid}': status 'design' needs at least one "
                            f"design_question with status 'open'")
        # An item can't be on the shipped board while a blocking manual step is
        # still outstanding — that's exactly what status 'manual' is for.
        if idea.get("status") in ("implemented", "deployed"):
            n = len(open_blockers(idea))
            if n:
                errs.append(f"'{iid}': status '{idea['status']}' with {n} "
                            f"unfinished blocker manual_step(s) — finish them "
                            f"or set status 'manual'")
        # An unknown field is round-tripped by emit_unknown(); refuse to write one
        # whose value that emitter can't reproduce faithfully, rather than mangle it.
        for key, val in idea.items():
            if key in FIELD_ORDER:
                continue
            if not isinstance(val, (str, int, float, bool, list, dict, type(None))):
                errs.append(f"'{iid}': unrecognised field '{key}' holds a value "
                            f"this editor cannot round-trip ({type(val).__name__})")
        errs.extend(_height_errors(iid, idea))
    return errs


def _height_errors(iid: str, idea: dict) -> list[str]:
    """Persisted textarea heights must be positive ints wherever they appear."""
    errs = []
    items = [idea] + list(idea.get("design_questions") or []) \
                   + [s for s in (idea.get("manual_steps") or [])
                      if isinstance(s, dict)]
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in HEIGHT_KEYS:
            val = item.get(key)
            if val is not None and (not isinstance(val, int)
                                    or isinstance(val, bool) or val <= 0):
                errs.append(f"'{iid}': {key} must be a positive integer, "
                            f"got {val!r}")
    return errs


def open_blockers(idea: dict) -> list[dict]:
    """Manual steps flagged as blockers that aren't done yet.

    Shared by the save-time gate, the editor's hand-off badge, and the autopilot
    resume rule — see CLAUDE-autopilot.md. Legacy bare-string steps are never
    blockers (the flag didn't exist when they were written).
    """
    return [s for s in (idea.get("manual_steps") or [])
            if isinstance(s, dict) and s.get("blocker")
            and s.get("status") != "done"]


def extra_validate(groups, players, epics=None) -> list[str]:
    """Structural checks for the editor-managed groups/players/epics blocks."""
    errs: list[str] = []
    if epics is not None:
        seen = set()
        gids = {g.get("id") for g in (groups or [])}
        for e in epics:
            eid = e.get("id", "")
            if not re.fullmatch(r"[a-z0-9-]+", eid or ""):
                errs.append(f"epic id '{eid}' must be lowercase letters/digits/hyphens")
            if eid in seen:
                errs.append(f"duplicate epic id '{eid}'")
            seen.add(eid)
            if not str(e.get("title", "")).strip():
                errs.append(f"epic '{eid}' needs a title")
            if groups is not None and e.get("group") not in gids:
                errs.append(f"epic '{eid}': unknown group {e.get('group')!r}")
    if groups is not None:
        seen = set()
        for g in groups:
            gid = g.get("id", "")
            if not re.fullmatch(r"[a-z0-9-]+", gid or ""):
                errs.append(f"group id '{gid}' must be lowercase letters/digits/hyphens")
            if gid in seen:
                errs.append(f"duplicate group id '{gid}'")
            seen.add(gid)
            if not str(g.get("title", "")).strip():
                errs.append(f"group '{gid}' needs a title")
    if players is not None:
        seen = set()
        for p in players:
            s = str(p).strip()
            if not s:
                errs.append("player roster has a blank name")
            if s in seen:
                errs.append(f"duplicate player '{s}'")
            seen.add(s)
    return errs


def _err_class(msg: str) -> str:
    """A validation error with its counts masked — 'same complaint as before?'."""
    return re.sub(r"\d+", "#", msg)


def normalize_ideas(ideas, groups=None) -> None:
    """Coerce posted ideas (and group orders) in place into their stored form.

    Runs before both fingerprinting and validation: the three-way merge compares
    posted ideas against ideas read from disk, which are already in stored form,
    so normalizing only one side would make untouched items read as edited.
    """
    if groups is not None:
        for g in groups:
            if str(g.get("order", "")).strip() != "":
                try:
                    g["order"] = int(g["order"])
                except (TypeError, ValueError):
                    pass
    for it in ideas:
        # Heights arrive as JS numbers/strings; coerce to int, and drop the
        # key entirely rather than persisting junk that would fail validation.
        # Must run BEFORE normalize_steps, which keeps step_h only when it is
        # already an int and would otherwise discard the browser's float.
        for holder in ([it] + list(it.get("design_questions") or [])
                       + [s for s in (it.get("manual_steps") or [])
                          if isinstance(s, dict)]):
            for key in HEIGHT_KEYS:
                if key not in holder:
                    continue
                if str(holder.get(key, "")).strip() == "":
                    holder.pop(key, None)
                    continue
                try:
                    holder[key] = int(float(holder[key]))
                except (TypeError, ValueError):
                    holder.pop(key, None)
        if it.get("manual_steps"):
            it["manual_steps"] = normalize_steps(it["manual_steps"])
        if it.get(UAT_FIELD):
            it[UAT_FIELD] = normalize_uat_credits(it[UAT_FIELD])
        if it.get(COMMENTS_FIELD):
            it[COMMENTS_FIELD] = normalize_comments(it[COMMENTS_FIELD])
        if it.get("impl_notes"):
            it["impl_notes"] = sanitize_notes(it["impl_notes"])
        # Strip any pasted chrome (e.g. Discord DOM) down to the whitelist
        # so the YAML — and every regenerate/publish from it — stays clean.
        if it.get("notes"):
            it["notes"] = sanitize_notes(it["notes"])


def read_links() -> dict:
    """The thread-matching proposals, or an empty set when nwnbot has not run."""
    try:
        with open(LINKS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError):
        return {"generated": "", "model": "", "proposals": []}
    if not isinstance(data, dict):
        return {"generated": "", "model": "", "proposals": []}
    data.setdefault("proposals", [])
    return data


def write_links(data: dict) -> None:
    """Replace the proposals file atomically, like read_dupes' writer."""
    tmp = LINKS_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, LINKS_PATH)


def validate_document(ideas, groups=None, players=None,
                      epics=None) -> tuple[list[str], list[str]]:
    """Run gen-roadmap's validate() plus our structural checks."""
    data = read_yaml()
    data["ideas"] = ideas
    if groups is not None:
        data["groups"] = groups
    if players is not None:
        data["players"] = players
    if epics is not None:
        data["epics"] = epics
    buf = io.StringIO()
    with redirect_stderr(buf):
        errors = GEN.validate(data)
    errors = (list(errors) + extra_validate(groups, players, epics)
              + validate_internal_fields(ideas))
    warnings = [ln.strip() for ln in buf.getvalue().splitlines() if ln.strip()]
    return errors, warnings


def regenerate() -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, str(GEN_PATH)],
        cwd=str(REPO), capture_output=True, text=True,
    )
    output = (proc.stdout + proc.stderr).strip()
    return proc.returncode == 0, output


# --------------------------------------------------------------------------
# Palette Finder — search where a blueprint lives in the toolset palette.
# Backed by module-index/palette_map.json (bin/gen-palette-map.py). Standalone:
# the Refresh button reruns that generator; it never touches the wiki or git.
# --------------------------------------------------------------------------
def load_palette_map() -> dict:
    """{'built': <iso or None>, 'entries': [...]} — empty if not built yet."""
    if not PALETTE_MAP_PATH.exists():
        return {"built": None, "entries": []}
    try:
        doc = json.loads(PALETTE_MAP_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"built": None, "entries": []}
    return {"built": doc.get("generated"), "entries": doc.get("entries", [])}


def search_palette(query: str, limit: int = 100) -> dict:
    data = load_palette_map()
    entries = data["entries"]
    q = (query or "").strip().lower()
    if q:
        hits = [e for e in entries
                if q in e.get("name", "").lower()
                or q in e.get("resref", "").lower()]
    else:
        hits = []
    return {"built": data["built"], "total": len(entries),
            "matched": len(hits), "results": hits[:limit]}


# --------------------------------------------------------------------------
# Per-idea environment — which realm an idea's code is actually in
# --------------------------------------------------------------------------
# DERIVED, never stored. It changes at every promotion with nobody editing
# anything, so a field in roadmap.yaml would be stale within a day. It is also
# deliberately NOT hung on the idea dicts: /api/data hands the browser the raw
# ideas array and the browser posts that array back on save, so a computed key
# on an idea would end up written into the YAML.
_env_lock = threading.Lock()
_env_cache: dict = {"head": None, "index": None}


def environment_map(ideas: list) -> dict:
    """{"by_id": {id: {state, label, why}}, "base", "season", "states": [...]}.

    The index behind it costs ~100ms, so it is cached against HEAD: one cheap
    `git rev-parse` per request, a rebuild only when a commit lands.
    """
    if RELNOTES is None:
        return {"by_id": {}, "base": "", "season": "", "states": [],
                "error": "bin/gen-release-notes.py could not be loaded"}
    try:
        head = _git("rev-parse", "HEAD").stdout.strip()
        with _env_lock:
            if _env_cache["head"] != head or _env_cache["index"] is None:
                _env_cache["index"] = RELNOTES.promotion_index()
                _env_cache["head"] = head
            index = _env_cache["index"]
        return {"by_id": RELNOTES.classify_all(ideas, index),
                "base": index["base"][:11],
                "season": index.get("season") or "",
                "states": [{"state": st, "label": RELNOTES.ENV_LABELS[st]}
                           for st in RELNOTES.ENV_ORDER]}
    except Exception as exc:  # noqa: BLE001
        # A badge is never worth failing the board over.
        return {"by_id": {}, "base": "", "season": "", "states": [],
                "error": str(exc)}


# How long the generator gets, per model. Ten minutes is sized for qwen36 at
# ~42 tok/s; `deepseek` generates at ~4 and can spend minutes paging 82.5 GB of
# weights off NVMe before its first token, so the same cap would kill a run that
# was working. The deterministic pass never goes near either number.
RELNOTES_TIMEOUT = 600
RELNOTES_MODEL_TIMEOUT = {"deepseek": 3900}


def release_notes(audience: str, flavor: bool = False,
                  model: str = "default") -> tuple[bool, str, str]:
    """(ok, markdown, warnings) from bin/gen-release-notes.py."""
    cmd = [sys.executable, str(RELNOTES_PATH), "--audience", audience]
    timeout = RELNOTES_TIMEOUT
    if flavor:
        cmd += ["--flavor", "--model", model]
        timeout = RELNOTES_MODEL_TIMEOUT.get(model, RELNOTES_TIMEOUT)
    proc = subprocess.run(cmd, cwd=str(REPO), capture_output=True, text=True,
                          timeout=timeout)
    return proc.returncode == 0, proc.stdout, proc.stderr.strip()


def refresh_palette_map() -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, str(PALETTE_GEN_PATH)],
        cwd=str(REPO), capture_output=True, text=True,
    )
    output = (proc.stdout + proc.stderr).strip()
    return proc.returncode == 0, output


# --------------------------------------------------------------------------
# "as of" timestamp — stamped on regenerate/publish in server-local time
# --------------------------------------------------------------------------
def server_tz() -> str:
    """Read TZ from server.env (e.g. 'America/Chicago'); default to it."""
    try:
        for ln in SERVER_ENV.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*(?:export\s+)?TZ\s*=\s*(.+?)\s*$", ln)
            if m:
                return m.group(1).strip().strip('"').strip("'")
    except OSError:
        pass
    return "America/Chicago"


# --------------------------------------------------------------------------
# Server log monitor — every realm on this box, interleaved
# --------------------------------------------------------------------------
# NO FALLBACK CONTAINER NAME, deliberately, anywhere below. This page used to
# tail a single container defaulting to the literal "nwnxee-homer-s2", which was
# harmless while that was the only container on the box and actively wrong the
# moment it was not: there are three environments (dev, the live season, an
# archived season), each with its own container, and a default silently tails
# SOMEONE ELSE'S SERVER. An admin reading the monitor page would be watching the
# wrong realm's log while believing it was this one — and log output looks
# plausible either way, so nothing about the screen would give it away. That is
# also why every line here carries its realm tag.
#
# Guessing is what caused the roadmapdb misrouting incident recorded in
# roadmap_publish.nwn_home_dir(). A loud failure is strictly better than a
# confident wrong answer.


# Colours match bin/watch-all-servers' ANSI palette (cyan / yellow / green /
# magenta). S3's pink is deliberately none of the _EXTRA_COLORS below, so a
# later season falling through to the spares can never share it.
_REALM_COLORS = {"DEV": "#56d4dd", "S1": "#d29922", "S2": "#3fb950", "S3": "#f778ba"}
_EXTRA_COLORS = ["#d2a8ff", "#79c0ff", "#ff7b72"]


def env_get(text: str, key: str) -> str:
    """One assignment out of a server.env, last one wins.

    Shared by realms() and live_repo(); same parse as bin/promote-to-prod's
    read_var() and bin/roadmap_publish.py's nwn_home_dir(), so the three never
    disagree about which realm a repo is.
    """
    m = None
    for ln in text.splitlines():
        hit = re.match(rf"\s*(?:export\s+)?{key}\s*=\s*(.+?)\s*$", ln)
        if hit:
            m = hit
    if not m:
        return ""
    val = m.group(1).strip()
    # A quoted value ends at its closing quote, and server.env comments most of
    # its season block INLINE after the quote:
    #     SEASON_WIKI_URL="https://homerslotr.com/"   # apex for the live season
    # Taking the quoted span (rather than stripping quotes off the whole line)
    # is what keeps that comment out of the value.
    if val[:1] in ('"', "'"):
        end = val.find(val[0], 1)
        return val[1:end] if end != -1 else val[1:]
    return val.split("#", 1)[0].strip()


def live_repo() -> tuple["Path | None", str]:
    """The production repo to publish the roadmap page into: (path, message).

    THE TARGET IS DISCOVERED, NOT CONFIGURED — the same rule bin/promote-to-prod
    uses: sibling nwn_homers_lotr* checkouts whose server.env says
    SEASON_ROLE=live. (None, msg) when there is nothing to do or the answer is
    ambiguous:

      * this repo IS the live realm — the ordinary publish already did it;
      * no live sibling — a dev box with no production checked out beside it;
      * more than one live realm — during a cutover overlap "production" is
        genuinely ambiguous, and a button may not guess which site the public
        roadmap belongs on.
    """
    if env_get(SERVER_ENV.read_text(encoding="utf-8") if SERVER_ENV.exists() else "",
               "SEASON_ROLE") == "live":
        return None, "live realm publish: skipped — this repo IS the live realm."
    found = []
    for repo in sorted(REPO.parent.glob("nwn_homers_lotr*")):
        if repo == REPO:
            continue
        env_file = repo / "server.env"
        try:
            text = env_file.read_text(encoding="utf-8")
        except OSError:
            continue
        if env_get(text, "SEASON_ROLE") == "live":
            found.append(repo)
    if not found:
        return None, "live realm publish: skipped — no sibling repo has SEASON_ROLE=live."
    if len(found) > 1:
        names = ", ".join(r.name for r in found)
        return None, ("live realm publish: SKIPPED — several live realms "
                      f"({names}). Publish by hand during a cutover overlap.")
    return found[0], ""


def live_target_mismatch(target: Path) -> str:
    """Warn when the roadmap link and the publish target disagree about which
    site production is — "" when they agree or either side is unset.

    Two independent facts have to name the same wiki: SEASON_LIVE_WIKI_URL here
    (what the editor's one roadmap link points at, written by season-brand.py)
    and SEASON_WIKI_URL over in the realm we just published into. They are set
    by different steps of a season cutover, so they can drift for exactly as
    long as it takes someone to notice — and the failure is silent: the page
    lands on one host while the admin checks the other.
    """
    def env(repo: Path, key: str) -> str:
        f = repo / "server.env"
        try:
            return env_get(f.read_text(encoding="utf-8"), key)
        except OSError:
            return ""
    ours = env(REPO, "SEASON_LIVE_WIKI_URL")
    theirs = env(target, "SEASON_WIKI_URL")
    if not ours or not theirs or ours.rstrip("/") == theirs.rstrip("/"):
        return ""
    return (f" WARNING: this repo calls production {ours} but {target.name} "
            f"publishes to {theirs} — re-run bin/season-brand.py.")


def storage_state(realm: dict) -> str:
    """"ok" | "fault" | "n/a" — is this realm sitting on its real data?

    Delegates to bin/season-volumes.sh rather than reimplementing the rule, for
    the same reason the noise blocklist lives in a shared file: bin/serve, the
    terminal monitor and this page must never disagree about whether a realm's
    storage is healthy. The shell function is the single definition; this is
    only a caller.

    "n/a" is a realm deliberately hosted on the HDD (the season 1 archive) —
    correct, not a fault. See the fstab-declared rule in season-volumes.sh.
    """
    dirs = [d for d in (realm.get("home_dir"), realm.get("run_dir")) if d]
    if not dirs:
        return "n/a"
    helper = REPO / "bin" / "season-volumes.sh"
    if not helper.is_file():
        return "n/a"
    try:
        proc = subprocess.run(
            ["bash", "-c", f'. "$1"; shift; season_volumes_status "$@"',
             "_", str(helper), *dirs],
            capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "n/a"
    states = {ln.split("\t", 1)[0] for ln in proc.stdout.splitlines() if ln.strip()}
    if not states:
        return "n/a"
    if states <= {"n/a"}:
        return "n/a"
    return "ok" if states <= {"ok", "n/a"} else "fault"


def realms() -> list[dict]:
    """Every Homer's LotR realm on this box, newest season first.

    A realm is a sibling repo of this one (nwn_homers_lotr, _s1, _s2, ...) whose
    server.env sets NWN_CONTAINER_NAME. Same discovery rule, same no-guessing
    rule and the same tag rule (dev is keyed on ROLE, seasons on NUM) as
    bin/watch-all-servers and bin/season-shortcuts.sh — the three must agree or
    the terminal monitor and this page label the same log differently.

    Repos without a server.env (nwn_homers_lotr_2009) drop out on their own.
    """
    out, extra = [], 0
    for repo in sorted(REPO.parent.glob("nwn_homers_lotr*")):
        env_file = repo / "server.env"
        try:
            text = env_file.read_text(encoding="utf-8")
        except OSError:
            continue
        container = env_get(text, "NWN_CONTAINER_NAME")
        if not container:
            continue
        role = env_get(text, "SEASON_ROLE")
        num = env_get(text, "SEASON_NUM")
        if role == "dev":
            tag, label, color = "DEV", "TEST realm", _REALM_COLORS["DEV"]
        else:
            tag = f"S{num or '?'}"
            label = f"Season {num or '?'} ({role or '?'})"
            color = _REALM_COLORS.get(tag)
            if color is None:
                color = _EXTRA_COLORS[extra % len(_EXTRA_COLORS)]
                extra += 1
        # Data dirs come along for the storage badge (see storage_state()).
        # Expanded by plain substitution, never eval/source: server.env is
        # greped here precisely so a stray line in it cannot execute.
        home_dir = (env_get(text, "NWN_HOME_DIR") or "").replace("$HOME", str(Path.home()))
        run_dir = (env_get(text, "NWN_RUN_DIR") or "").replace("$HOME", str(Path.home()))
        out.append({"tag": tag, "label": label, "container": container,
                    "color": color, "repo": repo.name,
                    "home_dir": home_dir, "run_dir": run_dir})
    # Live season above dev in the legend; dev is the noisiest and least urgent.
    out.sort(key=lambda r: (r["tag"] == "DEV", r["tag"]))
    return out


# podman --timestamps prefixes each line with RFC3339 nanoseconds, e.g.
# "2026-08-14T06:50:10.345643000-05:00 I [06:50:10] ...".
_TS_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?"
                    r"(?:Z|[+-]\d\d:?\d\d))\s?(.*)$", re.S)

# --- noise filter: the same blocklist bin/watch-all-servers uses --------------
# Roughly 95% of what the servers print is machinery talking to itself. The
# patterns live in bin/server-log-noise.txt so this page and the terminal
# monitor can never disagree about what a "clean" log looks like — see that
# file for the format and the rules on editing it.
NOISE_FILE = REPO / "bin" / "server-log-noise.txt"
_noise_cache: dict = {}

# Severity letters NWNX/Anvil actually emit: I=info N=notice W=warn E=error
# D=debug. W and E are exempt from the filter, always.
_SEV_RE = re.compile(r"^([IWEDN]) \[")
_FULL_TS_RE = re.compile(r"^\[\d{4}/\d\d/\d\d \d\d:\d\d:\d\d\.\d\d\d\] ")
_SHORT_TS_RE = re.compile(r"^\[\d\d:\d\d:\d\d\] ")
_LOGGER_RE = re.compile(r"^\[([A-Za-z][A-Za-z0-9_.]*)\] ")
_CPP_RE = re.compile(r"^\[[A-Za-z_]+\.cpp:\d+\] ")
# nwserver and NWNX share one fd, so records arrive welded together, e.g.
# `Server: Loading module "X"I [07:37:35] [NWNX_ServerLogRedirector] ...`.
_GLUE_RE = re.compile(r"(?<=.)(?=[IWEDN] \[\d)")


def noise_re() -> "re.Pattern | None":
    """Compiled blocklist, recompiled when the file changes on disk.

    Keyed on (mtime, size) rather than cached once: the editor is a long-lived
    systemd service, and an admin who edits the blocklist should not have to
    restart it to see the effect.
    """
    try:
        st = NOISE_FILE.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if _noise_cache.get("key") != key:
        pats = [ln.strip() for ln in
                NOISE_FILE.read_text(encoding="utf-8").splitlines()]
        pats = [p for p in pats if p and not p.startswith("#")]
        _noise_cache.clear()
        _noise_cache["key"] = key
        _noise_cache["re"] = re.compile("|".join(pats)) if pats else None
    return _noise_cache.get("re")


def tidy_log_line(raw: str, keep_noise: bool = False) -> list[tuple[str, str]]:
    """One raw container line -> the (severity, message) rows worth showing.

    Drops boilerplate, splits welded records, and strips the parts this page
    already shows in its own columns: the severity letter, the engine's own
    timestamp (podman's stamp is more accurate and is the sort key), and the
    logger name. Message tags we emit ourselves — [FORGE], [Bestiary],
    [ServerRestart] — are deliberately kept: a logger is a dotted namespace or
    an NWNX_* plugin, nothing else.

    Returns [] when the whole line was noise.
    """
    noise = None if keep_noise else noise_re()
    out: list[tuple[str, str]] = []
    for rec in _GLUE_RE.split(raw):
        rec = rec.lstrip(".")          # module-load progress dots
        if not rec.strip():
            continue
        sev, body = "", rec
        if _SEV_RE.match(rec):
            sev, body = rec[0], rec[2:]
            for pat in (_FULL_TS_RE, _SHORT_TS_RE):
                m = pat.match(body)
                if m:
                    body = body[m.end():]
                    break
        msg = body
        m = _LOGGER_RE.match(msg)
        if m and ("." in m.group(1) or m.group(1).startswith("NWNX")):
            msg = msg[m.end():]
            msg = _CPP_RE.sub("", msg)
        if msg.startswith("(Server) "):
            msg = msg[len("(Server) "):]
        # Match with the logger attached AND stripped: some patterns key off the
        # logger, others anchor on the bare message.
        if (noise is not None and sev not in ("W", "E")
                and (noise.search(body) or noise.search(msg))):
            continue
        out.append((sev, msg))
    return out


def server_log_tail_all(tail: int = 400,
                        raw: bool = False) -> tuple[list[dict], list[dict]]:
    """Recent logs from EVERY realm, interleaved chronologically and filtered.

    The web equivalent of `bin/watch-all-servers`, and filtered by the same
    blocklist (see tidy_log_line) so the two monitors show the same log. `raw`
    turns the filter off, the page's "raw" checkbox.

    `--timestamps` is what makes a true interleave possible: the container
    streams share no other clock, so without it "combined" would just mean three
    blocks stacked. Lines with no stamp are continuations and inherit the
    previous line's time, which keeps a multi-line stack trace together.

    Because the blocklist drops ~95% of the stream, `tail` is raised before it
    is applied — otherwise "last 600 lines" would mean about 30 useful ones.

    Returns (realm status rows, log lines).
    """
    found = realms()
    if not found:
        return [], [{"tag": "", "time": "", "text": (
            "No realms found. A realm is a sibling repo of "
            f"{REPO.name} with NWN_CONTAINER_NAME set in its server.env. "
            "Refusing to guess a container name — a wrong guess silently shows "
            "another realm's server.")}]

    # Ask podman for far more than we intend to show, because the blocklist is
    # about to throw most of it away. Capped so a busy realm can't blow the
    # response up.
    fetch = tail if raw else min(6000, tail * 12)

    status, rows = [], []
    for r in found:
        up = subprocess.run(["podman", "container", "exists", r["container"]],
                            capture_output=True).returncode == 0
        # "container is up" is a misleading green light if the realm is running
        # against an empty directory because its SSD bind mount is missing, so
        # the badge reports storage separately from liveness.
        status.append({**{k: r[k] for k in ("tag", "label", "container", "color")},
                       "ok": up, "storage": storage_state(r)})
        if not up:
            # \uffff sorts after every timestamp, so a down realm's notice sits
            # at the bottom of the stream where it is read last, rather than
            # buried somewhere in yesterday's log.
            rows.append(("\uffff" + r["tag"], r["tag"], "W",
                         f"container '{r['container']}' is not running — "
                         "waiting for it to come up..."))
            continue
        proc = subprocess.run(
            ["podman", "logs", "--timestamps", "--tail", str(fetch),
             r["container"]],
            capture_output=True, text=True,
        )
        text = (proc.stdout or "") + (proc.stderr or "")
        last = ""
        for line in text.rstrip("\n").splitlines():
            m = _TS_RE.match(line)
            if m:
                last, body = m.group(1), m.group(2)
            else:
                body = line
            # Sort key is the stamp; continuation lines reuse the previous one,
            # and a realm with no stamps at all sorts to the top rather than
            # crashing the merge. One raw line can yield several rows (welded
            # records) or none at all (noise).
            for sev, msg in tidy_log_line(body, keep_noise=raw):
                rows.append((last, r["tag"], sev, msg))

    # Lexicographic on the RFC3339 stamp is a correct chronological sort here
    # because every realm is a container on THIS host, so all stamps carry the
    # same UTC offset. (Cross-host realms would need real parsing.)
    rows.sort(key=lambda t: t[0])
    rows = rows[-tail:]                 # `tail` counts lines the admin SEES
    lines = [{"tag": tag, "time": (ts[11:19] if len(ts) >= 19 and ts[10:11] == "T"
                                   else ""), "sev": sev, "text": body}
             for ts, tag, sev, body in rows]
    if not lines:
        lines = [{"tag": "", "time": "", "sev": "",
                  "text": "(no log output yet)"}]
    return status, lines


def now_stamp() -> str:
    """Current date + local time + zone abbrev, e.g. '2026-06-23 14:30 CDT'."""
    try:
        tz = ZoneInfo(server_tz())
    except Exception:
        tz = ZoneInfo("America/Chicago")
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")


def server_today() -> str:
    """Today's date in the realm's timezone, ISO — what a new idea is dated."""
    try:
        tz = ZoneInfo(server_tz())
    except Exception:  # noqa: BLE001
        tz = ZoneInfo("America/Chicago")
    return datetime.now(tz).strftime("%Y-%m-%d")


def stamp_as_of() -> str:
    """Rewrite the `as_of:` line inside the meta block to the current stamp,
    preserving everything else verbatim. Returns the stamp written."""
    text = YAML_PATH.read_text(encoding="utf-8")
    stamp = now_stamp()
    new_text, n = re.subn(
        r'^(\s*as_of:\s*).*$', rf'\g<1>"{stamp}"', text, count=1, flags=re.M)
    if n:
        fd, tmp = tempfile.mkstemp(dir=str(REPO), prefix=".roadmap.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(new_text)
            os.replace(tmp, YAML_PATH)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    return stamp


# --------------------------------------------------------------------------
# Publish to wiki: body-swap docs.manual/Roadmap.html into docs/manual/, then
# commit (roadmap.yaml + both Roadmap.html) and push.
#
# The same two steps run TWICE: once in this repo, and once in the live season's
# repo (see publish_to_live_realm below), because each realm's wiki is served
# from its OWN docs/ by its own Cloudflare worker and a git push is the deploy.
# --------------------------------------------------------------------------
def roadmap_body() -> str:
    """The <body> of the page gen-roadmap.py just wrote — what gets swapped into
    a published wiki page's outer <main>."""
    src = SRC_ROADMAP.read_text(encoding="utf-8")
    m = re.search(r"<body[^>]*>(.*?)</body>", src, re.IGNORECASE | re.DOTALL)
    return (m.group(1) if m else src).strip("\n")


def publish_roadmap_to_docs(repo: Path = REPO, body: str | None = None) -> tuple[bool, str]:
    """Replicate nwn-wiki's manual-page publish for the roadmap alone: take the
    freshly generated source body and swap it into the already-published page's
    outer <main>, preserving the wiki header/footer/nav from the last full build.

    `repo` may be another realm's checkout, in which case `body` is THIS repo's
    freshly rendered body: only the dev realm renders the page (see the realm
    guard in bin/gen-roadmap.py), so the target keeps its own header/nav and
    takes dev's content.
    """
    docs_roadmap = repo / "docs" / "manual" / "Roadmap.html"
    if not docs_roadmap.exists():
        return False, (f"{docs_roadmap} does not exist — run a "
                       "full `nwn-manager wiki` build once before publishing.")
    if body is None:
        body = roadmap_body()

    published = docs_roadmap.read_text(encoding="utf-8")
    # Greedy: <main> appears only in the body region, so this spans the first
    # <main> to the last </main> (the outer wiki <main>).
    swapped, n = re.subn(r"<main>.*</main>",
                         lambda _: f"<main>\n{body}\n  </main>",
                         published, count=1, flags=re.DOTALL)
    if not n:
        return False, f"could not find <main> block in {docs_roadmap}"
    docs_roadmap.write_text(swapped, encoding="utf-8")
    try:
        shown = docs_roadmap.relative_to(REPO.parent)
    except ValueError:
        shown = docs_roadmap
    return True, f"published {shown}"


def _git(*args: str, repo: Path = REPO) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(repo),
                          capture_output=True, text=True)


# roadmap.yaml is deliberately absent from the live realm's pathspec: production
# gets the backlog file itself at the next bin/season-promote.sh, and that is
# what keeps its in-game Recent Updates sign showing PROMOTED work only.
LIVE_PUBLISH_PATHS = ["docs.manual/Roadmap.html", "docs/manual/Roadmap.html"]
DEV_PUBLISH_PATHS = ["roadmap.yaml", *LIVE_PUBLISH_PATHS]


def git_publish(repo: Path = REPO, paths: list[str] | None = None,
                rebase_first: bool = False) -> tuple[bool, str]:
    """Stage `paths`, commit with the standard message, and push. 'Nothing to
    commit' is treated as success (nothing to publish).

    `rebase_first` is for another realm's repo: its own wiki publisher commits
    and pushes to the same branch on a timer ("Auto Wiki Activity Refresh"), so
    a straight push can lose a race this repo never sees.
    """
    paths = paths or DEV_PUBLISH_PATHS
    label = "" if repo == REPO else f"[{repo.name}] "
    add = _git("add", "--", *paths, repo=repo)
    if add.returncode != 0:
        return False, f"{label}git add failed:\n{(add.stdout + add.stderr).strip()}"
    # Anything staged among our paths?
    staged = _git("diff", "--cached", "--quiet", "--", *paths, repo=repo)
    if staged.returncode == 0:
        return True, f"{label}nothing to commit — docs already up to date."
    commit = _git("commit", "-m", PUBLISH_COMMIT_MSG, "--", *paths, repo=repo)
    if commit.returncode != 0:
        return False, f"{label}git commit failed:\n{(commit.stdout + commit.stderr).strip()}"
    if rebase_first:
        # --autostash because the target realm is a WORKING repo, not a deploy
        # slot: its own wiki publisher leaves docs/ churn in the tree, and a
        # plain `pull --rebase` refuses outright on unstaged changes, which
        # would turn a routine race into a failed publish.
        _git("pull", "--rebase", "--autostash", "--quiet", repo=repo)
    push = _git("push", repo=repo)
    out = (commit.stdout + push.stdout + push.stderr).strip()
    if push.returncode != 0:
        return False, f"{label}committed but push failed:\n{out}"
    return True, f"{label}committed + pushed.\n{out}"


def publish_to_live_realm(body: str) -> tuple[bool, str]:
    """Copy the page this realm just rendered into the LIVE season's wiki, and
    push it — a git push to that repo IS the Cloudflare deploy.

    Why this exists: a player who reports a problem should see it tracked on the
    public roadmap right away, not at the next promotion. The PAGE travels now;
    roadmap.yaml and therefore the in-game Recent Updates sign still wait for
    bin/season-promote.sh, because those announce shipped code that production
    is not running yet.

    Both files are written: docs/manual/Roadmap.html is what the live site serves
    right now, and docs.manual/Roadmap.html is the source its next FULL wiki
    build folds back into docs/ — write only one and the nightly build undoes
    the publish.

    Never fatal. Everything here is a second realm on the same box, and no
    problem with it may cost this realm its own publish.
    """
    target, why = live_repo()
    if target is None:
        return True, why
    src = target / "docs.manual" / "Roadmap.html"
    if not src.parent.exists():
        return False, f"live realm publish FAILED: {src.parent} does not exist."
    ok, msg = publish_roadmap_to_docs(target, body)
    if not ok:
        return False, f"live realm publish FAILED: {msg}"
    src.write_text(SRC_ROADMAP.read_text(encoding="utf-8"), encoding="utf-8")

    # The credit sidecar travels with the page, for the same reason the page
    # travels: it is the other half of what a player sees. Without it the live
    # wiki renders player pages with no Ideas section at all, so a player who
    # reported a bug can read about it on the roadmap but is credited for it
    # nowhere -- and that credit is the whole point of the merit system.
    #
    # It is NOT committed (gitignored on both realms, derived from roadmap.yaml
    # on every gen-roadmap.py run). It only has to exist in the live realm's
    # working tree, because that is where that realm's own wiki build reads it.
    # Best-effort like everything else here: a missing or unwritable sidecar
    # must not cost this realm its publish.
    try:
        credits = GEN.CREDITS_PATH
        if credits.is_file():
            (target / credits.name).write_text(
                credits.read_text(encoding="utf-8"), encoding="utf-8")
    except OSError:
        pass

    git_ok, git_msg = git_publish(target, LIVE_PUBLISH_PATHS, rebase_first=True)
    return git_ok, (f"live realm ({target.name}): {msg}; {git_msg}"
                    + live_target_mismatch(target))


# --------------------------------------------------------------------------
# Access control
# --------------------------------------------------------------------------
# Which capability each route needs. Two entries are matched by prefix (noted
# below); everything else is an exact path match after the query string is
# stripped. A route missing from this table is DENIED, so adding an endpoint
# without deciding who may call it fails closed rather than shipping open.
#
# Ordering matters for the prefix entries in exactly the way the dispatch
# chains already document: "/api/meritplayers" must be tested before the
# "/api/merit" prefix or it is swallowed by it.
PUBLIC_ROUTES = frozenset(("/login", "/api/login"))
# Authenticated, but needing no particular capability.
ANY_USER_ROUTES = frozenset(("/api/logout", "/api/me"))

# A value may be a TUPLE of capabilities, meaning "any one of these". Exactly
# three routes need it, and all three for the same reason: the app shell and
# its version poll are served to staff (`view`) and to the anonymous `public`
# role (`view_public`) alike, and the two are deliberately disjoint -- a
# `view_public` holder must never reach /api/data. An alternation here is a
# smaller thing than a second table nobody remembers to update.
ROUTE_CAPS: dict[str, str | tuple[str, ...]] = {
    "/": ("view", "view_public"),
    "/index.html": ("view", "view_public"),
    "/api/data": "view",
    # The redacted projection -- bin/roadmap_public.py. Its own capability, so
    # `view` does NOT imply it and it does not imply `view`.
    "/api/public-data": "view_public",
    "/api/version": ("view", "view_public"),
    # Server status (bin/roadmap_status.py, fed by bin/netmon). Open to everyone
    # the board is open to; the payload itself is what differs -- WiFi link and
    # alerts are added server-side only for a `serverlog` holder.
    "/status": ("view", "view_public"),
    "/api/status": ("view", "view_public"),
    # Read-only merit views: a DM may look, but /api/award is gated on `merit`.
    # `merit_view` rather than `view` so a `tester` -- who must see the whole
    # backlog -- does not also see every player's balance and redemptions.
    "/api/meritplayers": "merit_view",
    "/api/merit": "merit_view",
    "/api/pending": "merit_view",
    "/api/audit": "audit_view",
    # Where this account has been. `view` because it is nothing but a record of
    # what you yourself already opened -- and every one of these reads and
    # writes is keyed on self.user.username, never on anything in the request,
    # so one account can neither read nor pollute another's history.
    "/api/history": "view",
    "/api/history/clear": "view",
    "/monitor": "serverlog",
    "/api/serverlog": "serverlog",
    "/api/palette": "palette",
    "/api/palette/refresh": "palette",
    # Release notes. Two paths because ROUTE_CAPS maps one path to one cap, and
    # the `admin` audience is a different document -- it carries hidden items
    # and the unclaimed commits. NOTE: neither goes in PREFIX_ROUTES. route_key()
    # matches ROUTE_CAPS exactly first, so both already resolve; a prefix entry
    # would collapse /api/release-notes/admin onto the weaker cap and hand a
    # tester the admin audience.
    "/api/release-notes": "release_notes",
    "/api/release-notes/models": "release_notes",
    "/api/release-notes/admin": "release_notes_admin",
    "/api/changes": "llm_review",
    "/api/changes/action": "llm_review",
    # Duplicate review. Gated on `edit` rather than `view`: approving a pair
    # writes `dupe_of`, and there is nothing to do on this page without that.
    "/dupes": "edit",
    "/api/dupes": "edit",
    "/api/dupes/action": "edit",
    "/api/save": "edit",
    "/api/step-status": "edit",
    # The tester lane. Narrow single-step writes, which is why they are safe to
    # hand a role that has no `edit` at all.
    "/api/uat-claim": "uat",
    "/api/uat-result": "uat",
    "/api/idea-comment": "uat",
    # Approving puts a player's report on the PUBLIC roadmap, so it is gated on
    # the same capability as promoting to a shipped status. `dm` and `bot`
    # deliberately lack it: neither a DM nor the sync bot can approve an idea.
    "/api/idea-approve": "promote_shipped",
    # Linking is not approving: it records that a thread and an idea are the
    # same work, which `edit` already covers, and which nwnbot itself must be
    # able to do to upload its proposals.
    "/api/thread-links": "edit",
    "/api/thread-links/action": "edit",
    # Asking nwnbot for a thread changes nothing in Discord by itself -- it
    # writes a flag the bot is still free to refuse -- so it sits at the same
    # bar as linking rather than at promote_shipped.
    "/api/discord-request": "edit",
    "/api/regenerate": "publish",
    "/api/publish": "publish",
    "/api/award": "merit",
    "/api/revoke": "merit",
    "/api/uat-award": "merit",
    "/api/uat-revoke": "merit",
}
# Paths whose real route is a prefix of the request path (the dispatch chains
# use startswith for these). Longest first so /api/meritplayers wins.
PREFIX_ROUTES = ("/api/meritplayers", "/api/serverlog", "/api/changes",
                 "/api/palette", "/api/merit", "/api/audit", "/index", "/monitor")
# Writes worth a line in the audit log, and the verb recorded for each.
AUDITED = {
    "/api/save": "roadmap.save",
    "/api/step-status": "roadmap.step",
    "/api/uat-claim": "uat.claim",
    "/api/uat-result": "uat.result",
    "/api/idea-comment": "idea.comment",
    "/api/idea-approve": "idea.approve",
    "/api/thread-links": "links.upload",
    "/api/thread-links/action": "links.act",
    "/api/discord-request": "idea.discord_request",
    "/api/regenerate": "roadmap.regenerate",
    "/api/publish": "roadmap.publish",
    "/api/award": "merit.award",
    "/api/revoke": "merit.revoke",
    "/api/uat-award": "merit.uat_award",
    "/api/uat-revoke": "merit.uat_revoke",
    "/api/changes/action": "llm.action",
    "/api/dupes/action": "roadmap.dupe",
    "/api/palette/refresh": "palette.refresh",
}
# A save posts the whole document, so these three are the routes that need the
# field-level check as well as the route-level one.
#: The lanes an untriaged report may be approved into, in board order. These
#: are exactly the open statuses: the three shipped ones are reached through
#: promote_shipped and the merit flow, never from the approval queue, and
#: `unlikely` is what Reject already does.
APPROVE_STATUSES = ("confirmed", "wip", "soon", "later", "planned")

#: Label per status, so the confirmation reads the way the board does.
#: "Up next" is `wip` and "In progress" is `confirmed` -- worth stating,
#: because both read the other way round.
STATUS_LABEL = {"confirmed": "In progress", "wip": "Up next", "soon": "Soon",
                "later": "Later", "planned": "Under consideration"}

DOCUMENT_WRITES = ("/api/save", "/api/regenerate", "/api/publish")
MAX_BODY = 8 * 1024 * 1024   # the ideas array is large; unbounded is a weapon
# Caps on the two free-text fields a tester can write. Generous enough for a
# real report, small enough that the YAML stays readable and the audit diff
# stays inside DIFF_MAX_LEN.
MAX_RESULT_LEN = 3000
MAX_COMMENT_LEN = 3000
# An idea's title becomes the name of its Discord forum thread, and Discord caps
# a thread name at 100 characters -- the API rejects the create outright with
# "In name: Must be between 1 and 100 in length", so an over-length title would
# mean no thread at all. nwnbot already guards that (`thread_title()` in
# nwn_discord_bot/nwnbot/sync.py cuts on a word boundary and appends an
# ellipsis), so the thread does get made; what it cannot do is match. And the
# name is fixed at creation -- the bot has CreateThread, PostMessage,
# ArchiveThread and SetThreadTags, and no rename action at all -- so a title
# trimmed AFTER its thread exists never reaches Discord.
#
# That is the whole value of enforcing it here: a title written under the cap
# mints a thread that matches it exactly, forever. It is also why the 41 titles
# that predate the cap are left alone rather than swept (see
# validate_title_lengths) -- most of them can no longer benefit.
MAX_TITLE_LEN = 100


def route_key(path: str) -> str:
    """Normalize a request path to the key ROUTE_CAPS is written in."""
    path = urllib.parse.urlparse(path or "/").path or "/"
    if path in ROUTE_CAPS or path in PUBLIC_ROUTES or path in ANY_USER_ROUTES:
        return path
    for prefix in PREFIX_ROUTES:
        if path.startswith(prefix):
            return prefix
    return path


def changed_summary(posted: list, disk: list, limit: int = 8) -> str:
    """Which ideas this write actually changes, for the audit log.

    "saved the document" is not a useful record when the page posts all ~600
    items every time; the ids that moved are. Both sides are already normalized
    by the caller, so a plain comparison is meaningful.
    """
    before = {i.get("id"): i for i in disk if isinstance(i, dict)}
    after = {i.get("id"): i for i in posted if isinstance(i, dict)}
    touched = [iid for iid in after if before.get(iid) != after[iid]]
    touched += [f"-{iid}" for iid in before if iid not in after]
    if not touched:
        return "no item changes"
    shown = ", ".join(sorted(touched)[:limit])
    return shown + (f" (+{len(touched) - limit} more)" if len(touched) > limit else "")


# --------------------------------------------------------------------------
# Per-field diffs — what actually moved inside an idea
# --------------------------------------------------------------------------
# changed_summary() above records WHICH ideas a write touched. That is the line
# in the audit table; this is what you get when you click the id in it. Nothing
# else can reconstruct it after the fact: write_document() replaces the file
# atomically with no .bak, and a plain /api/save never commits, so a diff not
# captured at write time is gone.
DIFF_MAX_ROWS = 400      # per audit entry; a mass rename must not write 50k rows
DIFF_MAX_LEN = 4000      # per side, characters


def flatten_idea(idea: dict) -> dict:
    """One idea as {field path: scalar}, so a diff can name the exact field.

    The LIST_FIELDS are lists of small mappings, and comparing them whole turns
    "step 3 went todo -> done" into "manual_steps changed" — useless in an audit
    table. Expanding them to `manual_steps[2].status` is the whole point of this
    function; everything else keeps its plain field name.
    """
    out: dict = {}
    for key, val in (idea or {}).items():
        if isinstance(val, list):
            for i, entry in enumerate(val):
                if isinstance(entry, dict):
                    for sub, sval in entry.items():
                        out[f"{key}[{i}].{sub}"] = sval
                else:
                    out[f"{key}[{i}]"] = entry
        else:
            out[key] = val
    return out


def _diff_value(val):
    """One side of a field change, JSON-encoded and capped. None means absent."""
    if val is None:
        return None
    try:
        text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(val)
    return text[:DIFF_MAX_LEN]


def idea_field_diff(before_ideas, after_ideas,
                    max_rows: int = DIFF_MAX_ROWS) -> list[tuple]:
    """(idea_id, kind, field, before, after) for every field this write moves.

    Both sides are deep-copied and normalized before comparison. Callers hand us
    whatever they happen to have — /api/save posts an already-normalized
    document, _step_write mutates a raw parse — and normalizing only one side
    would report every re-added `blocker: false` as a change the user made.
    """
    before = copy.deepcopy(list(before_ideas or []))
    after = copy.deepcopy(list(after_ideas or []))
    normalize_ideas(before)
    normalize_ideas(after)
    old = {i.get("id"): i for i in before if isinstance(i, dict)}
    new = {i.get("id"): i for i in after if isinstance(i, dict)}

    rows: list[tuple] = []
    truncated = False
    for iid in sorted(set(old) | set(new), key=lambda x: str(x)):
        if truncated:
            break
        a, b = old.get(iid), new.get(iid)
        if a == b:
            continue
        kind = "added" if a is None else "removed" if b is None else "change"
        fa, fb = flatten_idea(a or {}), flatten_idea(b or {})
        for field in sorted(set(fa) | set(fb)):
            if fa.get(field) == fb.get(field):
                continue
            if len(rows) >= max_rows:
                truncated = True
                break
            rows.append((str(iid), kind, field,
                         _diff_value(fa.get(field)), _diff_value(fb.get(field))))
    if truncated:
        rows.append(("", "note", "_truncated", None,
                     f"more than {max_rows} field changes; the rest were not recorded"))
    return rows


def status_label(status: str) -> str:
    """Human label for a status id, for permission-denied messages."""
    meta = STATUS.get(status) or {}
    return meta.get("label") or str(status)


# One connection per thread: sqlite3 objects are not shareable across threads,
# and ThreadingHTTPServer hands every request its own.
_auth_local = threading.local()


def auth_db():
    conn = getattr(_auth_local, "conn", None)
    if conn is None:
        conn = _auth_local.conn = AUTH.connect()
    return conn


# --------------------------------------------------------------------------
# Recent changes — a read-only window onto the audit log
# --------------------------------------------------------------------------
# The audit table is append-only and, until now, was read only by
# bin/roadmap-users.py. "Who published that?" / "who moved this to
# implemented?" is a question the admin and the DMs ask each other in chat, so
# the last week of it belongs in the editor. Read-only on purpose: there is no
# route that writes or prunes audit rows, and there should not be — an audit
# log you can edit from the UI it audits is decoration.
AUDIT_DAYS = 7
AUDIT_MAX_DAYS = 90      # the ceiling on ?days=, so a URL cannot ask for all time
AUDIT_LIMIT = 500        # rows, newest first; a busy week is ~100


def recent_audit(days: int = AUDIT_DAYS) -> dict:
    """The last `days` of audit rows, newest first."""
    since = int(time.time()) - days * 86400
    try:
        rows = AUTH.read_audit(auth_db(), since=since, limit=AUDIT_LIMIT)
    except sqlite3.Error as e:
        return {"available": False, "days": days, "rows": [], "count": 0,
                "truncated": False, "reason": str(e)}
    # Which of these rows have a per-field diff to link to, in one grouped
    # query. Built from the diff table rather than by parsing the detail text:
    # changed_summary() caps that at 8 ids with a "(+N more)" tail, so the text
    # is lossy and this map is not.
    try:
        marks = AUTH.audit_diff_ids(auth_db(), [r.get("id") for r in rows])
    except sqlite3.Error:
        marks = {}
    for r in rows:
        r["diff_ids"] = marks.get(r.get("id"), {})
    return {"available": True, "days": days, "rows": rows, "count": len(rows),
            "truncated": len(rows) >= AUDIT_LIMIT, "limit": AUDIT_LIMIT}


def audit_diff(entry: str, idea: str = "") -> dict:
    """The per-field before/after recorded against one audit entry."""
    try:
        audit_id = int(entry)
    except (TypeError, ValueError):
        return {"ok": False, "rows": [], "reason": "bad entry id"}
    try:
        rows = AUTH.read_audit_diff(auth_db(), audit_id, idea_id=idea)
    except sqlite3.Error as e:
        return {"ok": False, "rows": [], "reason": str(e)}
    return {"ok": True, "entry": audit_id, "idea": idea, "rows": rows,
            "count": len(rows), "keep_days": AUTH.DIFF_KEEP_DAYS}


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    # Set by _gate() before any route runs. Never None once _gate() has run: a
    # request with no session becomes AUTH.anonymous_user(), the `public` role.
    user: "AUTH.User | None" = None
    #: Did this request carry a session cookie at all? _gate() tells "expired
    #: session" (401, log in again) from "stranger" (the public view) with it.
    had_cookie: bool = False

    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: list | None = None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for name, value in (extra or []):
                self.send_header(name, value)
            # The page IS the app — there is no separate bundle to version.
            # Without this a browser can keep serving an older copy of the
            # editor from cache after a restart, which looks exactly like "the
            # fix didn't work".
            self.send_header("Cache-Control", "no-store, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError) as e:
            # The client hung up before we finished replying. There is nobody
            # left to tell, and it is not a fault of ours: a closed tab or a
            # dropped tunnel is ordinary. Log one line instead of a traceback,
            # and let the handler return normally. Note this can fire on the
            # error response itself, which is how a 400 for a truncated body
            # used to produce a confusing two-exception traceback.
            print(f"[info] client hung up before the reply was sent "
                  f"({type(e).__name__}: {self.command} {self.path})",
                  file=sys.stderr)

    def _json(self, obj, code: int = 200, extra: list | None = None):
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json", extra)

    # ----------------------------------------------------------------------
    # Authentication and authorization
    # ----------------------------------------------------------------------
    def client_ip(self) -> str:
        """The real client address, for the audit log and the login throttle.

        Behind the Cloudflare Tunnel every request arrives from 127.0.0.1, so
        the socket peer alone would record — and throttle — one address for the
        whole internet. CF-Connecting-IP carries the real one, but it is a
        header, i.e. anything a client cares to type: trust it ONLY when the
        connection really came from loopback, which is the only place the
        tunnel can be.
        """
        peer = (self.client_address or ("", ))[0] or ""
        if peer in ("127.0.0.1", "::1"):
            fwd = (self.headers.get("CF-Connecting-IP") or "").strip()
            if fwd and len(fwd) <= 45 and "\n" not in fwd:
                return fwd
        return peer

    def _release_notes(self) -> None:
        """GET /api/release-notes[?audience=&flavor=&model=] | /admin | /models.

        The cap is carried by the PATH (see ROUTE_CAPS), so the audience given
        in the query string must be checked against it here -- otherwise
        ?audience=admin on the tester-visible path would hand over the admin
        document with the route gate none the wiser.
        """
        if RELNOTES is None:
            return self._json({"ok": False, "errors": [
                "bin/gen-release-notes.py could not be loaded"]}, 503)

        parts = urllib.parse.urlparse(self.path)
        route = parts.path
        q = urllib.parse.parse_qs(parts.query)

        if route == "/api/release-notes/models":
            # Rows straight from the generator: name, label, hint and how the
            # name is known (registry / served / extra / error). See
            # gen-release-notes.available_models().
            return self._json({"ok": True, "models": RELNOTES.available_models()})

        if route == "/api/release-notes/admin":
            audience = "admin"
        else:
            audience = (q.get("audience") or ["testers"])[0]
            if audience not in ("testers", "players"):
                return self._json({"ok": False, "errors": [
                    "this route serves the testers and players audiences; the "
                    "admin audience is at /api/release-notes/admin"]}, 403)

        flavor = (q.get("flavor") or ["0"])[0] == "1"
        model = (q.get("model") or ["default"])[0]
        try:
            ok, markdown, warnings = release_notes(audience, flavor, model)
        except subprocess.TimeoutExpired as exc:
            mins = max(1, int(exc.timeout or RELNOTES_TIMEOUT) // 60)
            return self._json({"ok": False, "errors": [
                f"the release-notes generator timed out ({mins} min) on "
                f"model {model!r}"]}, 504)
        return self._json({"ok": ok, "audience": audience, "markdown": markdown,
                           "warnings": warnings, "flavored": flavor,
                           "model": model})

    def _cookies(self) -> dict:
        jar = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.partition("=")
            name = name.strip()
            if name:
                jar[name] = value.strip()
        return jar

    def _set_cookie(self, token: str, *, clear: bool = False) -> list:
        bits = [f"{AUTH.SESSION_COOKIE}={token}", "Path=/", "HttpOnly",
                "SameSite=Lax"]
        # The browser talks https to Cloudflare even though this process serves
        # plain http on loopback, so Secure is correct in the deployed shape.
        # Testing against http://localhost directly needs it off.
        if os.environ.get("ROADMAP_AUTH_INSECURE_COOKIE", "") not in ("1", "true"):
            bits.append("Secure")
        bits.append("Max-Age=0" if clear
                    else f"Max-Age={AUTH.SESSION_DAYS * 86400}")
        return [("Set-Cookie", "; ".join(bits))]

    def _resolve_user(self):
        """The signed-in user, or None.

        `None` means "this request carries no usable session" and says nothing
        about why. _gate() needs the why -- no cookie at all is a stranger who
        may be shown the public view, while a cookie that failed to resolve is
        a staff session that expired and must be told so rather than silently
        demoted -- so it reads self.had_cookie alongside the return value.
        """
        token = self._cookies().get(AUTH.SESSION_COOKIE, "")
        self.had_cookie = bool(token)
        if not token:
            return None
        try:
            return AUTH.resolve_session(auth_db(), token)
        except sqlite3.Error as exc:
            print(f"[warn] auth lookup failed: {exc}", file=sys.stderr)
            return None

    def _deny(self, code: int, message: str, *, wants_html: bool):
        """Refuse a request the way its caller can actually understand.

        A browser hitting a page gets a redirect to the login form; a fetch()
        gets JSON in the shape the editor's existing error banner renders, so
        an expired session reads as "log in again" rather than the bare
        "NetworkError" an unhandled non-200 produces.
        """
        if wants_html and code == 401:
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._json({"ok": False, "auth": code == 401, "errors": [message],
                    "message": message}, code)

    def _gate(self) -> bool:
        """Resolve the session and check the route's capability.

        Returns True when the request may proceed; otherwise it has already
        answered. Every route goes through here — the table fails closed, so a
        new endpoint that nobody classified is denied rather than exposed.
        """
        path = urllib.parse.urlparse(self.path or "/").path or "/"
        key = route_key(self.path)
        wants_html = not path.startswith("/api/")

        if key in PUBLIC_ROUTES:
            self.user = self._resolve_user()
            return True

        self.user = self._resolve_user()
        if self.user is None:
            # No cookie at all: a stranger, not a lapsed session. Resolve them
            # to the anonymous `public` role and let the SAME capability check
            # below decide what they may have -- the table still fails closed,
            # and `public` holds exactly one capability, so a route nobody
            # classified is as firmly denied to them as to anyone else.
            #
            # A cookie that did not resolve is the other case and keeps its
            # 401: an expired staff session that silently became the public
            # view would read as "the editor lost half its features".
            #
            # ANY_USER_ROUTES is excluded: /api/logout and /api/me are about an
            # account, and a stranger has none. Letting the anonymous role
            # through would mean a logout row in the audit log per anonymous
            # POST, which is exactly the log-spam the denial rule below avoids.
            if self.had_cookie or key in ANY_USER_ROUTES:
                self._deny(401, "Your session has expired — please log in again.",
                           wants_html=wants_html)
                return False
            self.user = AUTH.anonymous_user()
        if key in ANY_USER_ROUTES:
            return True

        cap = ROUTE_CAPS.get(key)
        if cap is None:
            # Unknown route. do_GET/do_POST render their own 404s, but a route
            # nobody classified must never reach them with a session attached.
            self._deny(404, "No such endpoint.", wants_html=False)
            return False
        wanted = (cap,) if isinstance(cap, str) else tuple(cap)
        if not any(self.user.can(c) for c in wanted):
            need = " or ".join(wanted)
            # Anonymous denials are not audited. The audit log is a record of
            # what the people with accounts did; every crawler, scanner and
            # mistyped URL that reaches a public hostname would otherwise bury
            # it, which is the same reasoning that keeps /api/history out of
            # AUDITED. A stranger who finds a gated route simply gets a 403.
            if self.user.role != AUTH.ANON_ROLE:
                AUTH.audit(auth_db(), "denied.route", user=self.user,
                           ip=self.client_ip(),
                           detail=f"{self.command} {path} needs {need}")
            self._deny(403, f"Your role ({AUTH.ROLE_LABELS.get(self.user.role, self.user.role)}) "
                            f"does not have access to this ({need}).",
                       wants_html=False)
            return False
        return True

    def _dupes_payload(self) -> dict:
        """Suggestions joined to what roadmap.yaml says *now*.

        The sidecar is a snapshot of a machine's opinion at some past moment, so
        every pair is re-checked against the live document before it is shown: an
        item that has since been deleted, or already carries `dupe_of`, is marked
        rather than offered again. Otherwise the page would keep proposing a
        merge you already made.
        """
        doc = read_dupes()
        by_id = {i.get("id"): i for i in (read_yaml().get("ideas") or [])
                 if isinstance(i, dict) and i.get("id")}
        pairs = []
        for pair in doc.get("pairs") or []:
            a_id, b_id = pair.get("a"), pair.get("b")
            a_idea, b_idea = by_id.get(a_id), by_id.get(b_id)
            row = dict(pair)
            row["gone"] = [i for i in (a_id, b_id) if i not in by_id]
            row["live"] = {
                side: None if idea is None else {
                    "title": idea.get("title") or "",
                    "group": idea.get("group") or "",
                    "status": idea.get("status") or "",
                    "type": idea.get("type") or "",
                    "player": idea.get("player") or "",
                    "dupe_of": idea.get("dupe_of") or "",
                    "merit_awarded": bool(idea.get("merit_awarded")),
                }
                for side, idea in (("a", a_idea), ("b", b_idea))
            }
            # Already merged, by this page or by hand. Either way: not a question.
            row["already"] = ((a_idea or {}).get("dupe_of") == b_id
                              or (b_idea or {}).get("dupe_of") == a_id)
            pairs.append(row)
        return {"generated": doc.get("generated", ""), "model": doc.get("model", ""),
                "method": doc.get("method", ""), "pairs": pairs,
                "missing": bool(doc.get("missing")), "error": doc.get("error", ""),
                "version": yaml_version(), "me": getattr(self.user, "label", "")}

    def _dupes_write(self, payload):
        """Record one verdict, and for an approval set `dupe_of` as well.

        Narrower than /api/save on purpose, in the same spirit as _step_write:
        it re-reads roadmap.yaml, touches one field on one item, and never
        regenerates or commits. A rejection touches roadmap.yaml not at all --
        it is a note to the machine that this pair was considered and declined,
        which is the half of the record the roadmap itself cannot hold.
        """
        pair_id = str(payload.get("id") or "")
        verdict = str(payload.get("verdict") or "")
        if verdict not in ("a", "b", "no", "unsure", ""):
            return self._json({"ok": False, "errors": [f"bad verdict {verdict!r}"]},
                              400)
        doc = read_dupes()
        pair = next((x for x in doc.get("pairs") or []
                     if x.get("id") == pair_id), None)
        if pair is None:
            return self._json({"ok": False, "errors": [f"no such pair '{pair_id}'"]},
                              404)

        message = "Recorded."
        if verdict in ("a", "b"):
            dupe_id = pair["a"] if verdict == "a" else pair["b"]
            canon_id = pair["b"] if verdict == "a" else pair["a"]
            data = read_yaml()
            ideas = data.get("ideas") or []
            dupe = next((i for i in ideas if i.get("id") == dupe_id), None)
            canon = next((i for i in ideas if i.get("id") == canon_id), None)
            if dupe is None or canon is None:
                missing = dupe_id if dupe is None else canon_id
                return self._json({"ok": False, "stale": True,
                                   "errors": [f"'{missing}' is no longer in the "
                                              f"roadmap — reload the page."]}, 409)
            # A dupe row must never point at another dupe row: follow the chain
            # to whatever actually governs, exactly as the roadmap reader does.
            seen, cursor = set(), canon
            while cursor.get("dupe_of") and cursor["dupe_of"] not in seen:
                seen.add(cursor["dupe_of"])
                nxt = next((i for i in ideas
                            if i.get("id") == cursor["dupe_of"]), None)
                if nxt is None:
                    break
                cursor = nxt
            canon_id = cursor.get("id", canon_id)
            if canon_id == dupe_id:
                return self._json({"ok": False, "errors": [
                    "that would point an item at itself — the other side is "
                    "already a duplicate of this one."]}, 400)
            # Re-pointing an existing merge is destructive and is never what a
            # click on a *suggestion* meant: the pair the page offered is not the
            # merge that is already recorded. Refuse and say what is there, so
            # undoing the old link stays a deliberate act in the editor.
            existing = dupe.get("dupe_of")
            if existing and existing != canon_id:
                return self._json({"ok": False, "errors": [
                    f"'{dupe_id}' is already a duplicate of '{existing}'. "
                    f"Clear that in the editor first if you want it pointed at "
                    f"'{canon_id}' instead."]}, 409)

            before = copy.deepcopy(ideas)
            dupe["dupe_of"] = canon_id
            errors, warnings = validate_document(ideas, data.get("groups"),
                                                 data.get("players"),
                                                 data.get("epics"))
            if errors:
                return self._json({"ok": False, "errors": errors}, 400)
            denied = AUTH.enforce_idea_permissions(self.user.caps, ideas, before,
                                                   status_label=status_label)
            if denied:
                AUTH.audit(auth_db(), "denied.field", user=self.user,
                           ip=self.client_ip(), detail=f"/api/dupes/action: {denied[0]}")
                return self._json({"ok": False, "errors": denied}, 403)
            write_document(ideas, data.get("groups"), data.get("players"),
                           data.get("epics"))
            message = f"{dupe_id} is now a duplicate of {canon_id}."

        pair["verdict"] = verdict or None
        pair["verdict_by"] = getattr(self.user, "label", "")
        pair["verdict_at"] = datetime.now(
            timezone.utc).isoformat(timespec="seconds")
        pair["note"] = str(payload.get("note") or "")[:500]
        write_dupes(doc)
        return self._json({"ok": True, "message": message,
                           "version": yaml_version()})

    def _links_payload(self):
        """The proposals, re-joined against live roadmap.yaml.

        Like _dupes_payload: the file is a snapshot of what nwnbot saw, and an
        idea may have been renamed, linked or deleted since. Resolving here
        means the page never shows a button that cannot work.
        """
        data = read_links()
        ideas = {i.get("id"): i for i in (read_yaml().get("ideas") or [])}
        linked_threads = {
            str((i.get("discord") or {}).get("thread_id") or "")
            for i in ideas.values() if isinstance(i.get("discord"), dict)}
        rows = []
        for row in data.get("proposals") or []:
            row = dict(row)
            row["done"] = str(row.get("thread_id") or "") in linked_threads
            cands = []
            for c in row.get("candidates") or []:
                c = dict(c)
                live = ideas.get(c.get("id"))
                c["gone"] = live is None
                if live is not None:
                    c["title"] = live.get("title") or c.get("title")
                    c["status"] = live.get("status")
                    c["taken"] = bool(live.get("discord"))
                cands.append(c)
            row["candidates"] = cands
            rows.append(row)
        data["proposals"] = rows
        return data

    def _links_write(self, payload):
        """Confirm or dismiss one thread-to-idea match.

        Confirming writes `discord` onto the idea, which is all it takes: both
        planners fall back to that field, so one write links the pair in both
        directions. Narrow, like _dupes_write -- re-read, touch one item, save.

        A wrong link would post one player's status updates and merit
        announcements into another player's thread, so the refusals below are
        the point of the endpoint, not decoration.
        """
        thread_id = str(payload.get("thread_id") or "")
        action = str(payload.get("action") or "")
        if action not in ("link", "dismiss"):
            return self._json({"ok": False,
                               "errors": [f"bad action {action!r}"]}, 400)

        doc = read_links()
        row = next((r for r in doc.get("proposals") or []
                    if str(r.get("thread_id")) == thread_id), None)
        if row is None:
            return self._json({"ok": False,
                               "errors": [f"no proposal for thread {thread_id}"]}, 404)

        if action == "dismiss":
            row["verdict"] = "none"
            row["verdict_by"] = getattr(self.user, "label", "")
            row["verdict_at"] = datetime.now(timezone.utc).isoformat(
                timespec="seconds")
            write_links(doc)
            return self._json({"ok": True,
                               "message": f"thread {thread_id} left unlinked."})

        idea_id = str(payload.get("idea_id") or "")
        data = read_yaml()
        ideas = data.get("ideas") or []
        idea = next((i for i in ideas if i.get("id") == idea_id), None)
        if idea is None:
            return self._json({"ok": False, "stale": True, "errors": [
                f"'{idea_id}' is not in the roadmap - reload."]}, 409)
        existing = idea.get("discord")
        if isinstance(existing, dict) and existing.get("thread_id"):
            if str(existing["thread_id"]) == thread_id:
                return self._json({"ok": False, "stale": True, "errors": [
                    f"'{idea_id}' is already linked to that thread."]}, 409)
            return self._json({"ok": False, "errors": [
                f"'{idea_id}' is already linked to thread "
                f"{existing['thread_id']}. Clear that first if you want it "
                f"pointed at this one."]}, 409)
        # One thread, one idea: linking a thread twice would duplicate every
        # future status post into it.
        clash = next((i for i in ideas
                      if isinstance(i.get("discord"), dict)
                      and str(i["discord"].get("thread_id")) == thread_id), None)
        if clash is not None:
            return self._json({"ok": False, "errors": [
                f"that thread is already linked to '{clash.get('id')}'."]}, 409)

        idea["discord"] = {"thread_id": thread_id,
                           "channel_id": str(row.get("channel_id") or ""),
                           "url": str(row.get("url") or "")}
        row["verdict"] = idea_id
        row["verdict_by"] = getattr(self.user, "label", "")
        row["verdict_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        write_links(doc)
        return self._finish_tester_write(ideas, idea, idea_id,
                                         f"linked '{idea_id}' to that thread.")

    def _discord_request_write(self, payload):
        """Ask nwnbot for a forum thread on one idea -- or cancel the ask.

        Narrow, like _links_write: re-read, touch one item, save. The write IS
        the mechanism; nothing here talks to Discord and nothing here can. The
        bot finds out because roadmap.yaml's version hash moved.

        The refusals below are the point of the endpoint. Two of them stop an
        idea sitting in `pending` forever for a reason the bot would only
        re-discover every cycle, and `recreate` is the one action in this whole
        file that clears an existing `discord` link -- allowed only once the
        bot has reported the thread gone, so _links_write's "one thread, one
        idea, never silently repoint" invariant still holds. The dead mapping
        is kept in `replaces` so the audit trail can still name it.
        """
        idea_id = str(payload.get("id") or "")
        action = str(payload.get("action") or "")
        if action not in ("request", "cancel", "recreate"):
            return self._json({"ok": False,
                               "errors": [f"bad action {action!r}"]}, 400)

        data = read_yaml()
        ideas = data.get("ideas") or []
        idea = next((i for i in ideas if i.get("id") == idea_id), None)
        if idea is None:
            return self._json({"ok": False, "stale": True, "errors": [
                f"'{idea_id}' is not in the roadmap - reload."]}, 409)

        req = idea.get(DISCORD_REQUEST_FIELD)
        req = req if isinstance(req, dict) else {}
        link = idea.get("discord")
        link = link if isinstance(link, dict) else {}

        if action == "cancel":
            if not req:
                return self._json({"ok": False, "stale": True, "errors": [
                    f"'{idea_id}' has no open thread request."]}, 409)
            idea.pop(DISCORD_REQUEST_FIELD, None)
            return self._finish_tester_write(
                ideas, idea, idea_id,
                f"thread request on '{idea_id}' cancelled.")

        if idea.get("hidden"):
            return self._json({"ok": False, "errors": [
                f"'{idea_id}' is hidden, so it gets no public thread. Unhide "
                f"it first."]}, 409)
        if idea.get("dupe_of"):
            return self._json({"ok": False, "errors": [
                f"'{idea_id}' is a duplicate of '{idea['dupe_of']}' -- the "
                f"canonical item is the one that carries the thread."]}, 409)

        if action == "recreate":
            if req.get("state") != "missing":
                return self._json({"ok": False, "errors": [
                    f"'{idea_id}' has not been reported missing from Discord, "
                    f"so there is no dead link to replace."]}, 409)
        elif link.get("url") or link.get("thread_id"):
            return self._json({"ok": False, "stale": True, "errors": [
                f"'{idea_id}' is already linked to a thread - reload."]}, 409)

        entry = {"state": "pending",
                 "by": getattr(self.user, "label", "") or "",
                 "at": datetime.now(timezone.utc).date().isoformat()}
        if action == "recreate":
            replaces = dict(link) if link else dict(req.get("replaces") or {})
            if replaces:
                entry["replaces"] = replaces
            idea.pop("discord", None)
        idea[DISCORD_REQUEST_FIELD] = entry
        return self._finish_tester_write(
            ideas, idea, idea_id,
            f"asked nwnbot for a thread on '{idea_id}' - it polls every 30 "
            f"seconds, so give it a moment.")

    def _approve_write(self, payload):
        """Answer one pending idea: approve it, merge it, or reject it.

        Narrower than /api/save on purpose, like _dupes_write and
        _comment_write: re-read roadmap.yaml, touch one item, write. Gated on
        `promote_shipped` in ROUTE_CAPS -- approving is what puts a player's
        report on the PUBLIC roadmap, which is the same kind of decision `dm`
        and `bot` are already denied for shipped statuses.

        nwnbot sets `triage: true` and can never clear it: its planner refuses
        to plan the write and its client refuses to send it. Clearing it is
        this endpoint, and this endpoint is the admin.
        """
        iid = str(payload.get("id") or "")
        action = str(payload.get("action") or "")
        if action not in ("approve", "merge", "reject"):
            return self._json({"ok": False,
                               "errors": [f"bad action {action!r}"]}, 400)
        data = read_yaml()
        ideas = data.get("ideas") or []
        idea = next((i for i in ideas if i.get("id") == iid), None)
        if idea is None:
            return self._json({"ok": False,
                               "errors": [f"no such idea '{iid}'"]}, 404)
        if not idea.get("triage"):
            # Answered already, in another tab or by someone else. Refusing is
            # kinder than silently re-approving something already merged.
            return self._json({"ok": False, "stale": True, "errors": [
                f"'{iid}' is not awaiting approval any more - reload."]}, 409)

        if action == "approve":
            # Approving IS the triage decision, so the lane is part of it: a
            # single "approve" that always landed in `planned` meant every
            # accepted report needed a second visit to say where it actually
            # sits. Restricted to the open lanes -- a shipped status is
            # promote_shipped's own business and merit's, and arriving there
            # straight from an untriaged report would skip both.
            status = str(payload.get("status") or "planned")
            if status not in APPROVE_STATUSES:
                return self._json({"ok": False, "errors": [
                    f"cannot approve straight into {status!r}"]}, 400)
            idea.pop("triage", None)
            idea.pop("hidden", None)
            idea["status"] = status
            message = (f"'{iid}' is on the roadmap as "
                       f"{STATUS_LABEL.get(status, status)}.")
        elif action == "reject":
            idea.pop("triage", None)
            idea["status"] = "unlikely"
            message = f"'{iid}' marked unlikely."
        else:
            canon_id = str(payload.get("dupe_of") or "")
            canon = next((i for i in ideas if i.get("id") == canon_id), None)
            if canon is None:
                return self._json({"ok": False, "stale": True, "errors": [
                    f"'{canon_id}' is not in the roadmap - reload."]}, 409)
            # A dupe row must never point at another dupe row: walk to whatever
            # governs, exactly as _dupes_write and the roadmap reader do.
            seen, cursor = set(), canon
            while cursor.get("dupe_of") and cursor["dupe_of"] not in seen:
                seen.add(cursor["dupe_of"])
                nxt = next((i for i in ideas
                            if i.get("id") == cursor["dupe_of"]), None)
                if nxt is None:
                    break
                cursor = nxt
            canon_id = cursor.get("id", canon_id)
            if canon_id == iid:
                return self._json({"ok": False, "errors": [
                    "that would point an item at itself."]}, 400)
            # The admin's rule: an idea is not reopened once it has shipped.
            # A report matching shipped work is a story of its own -- most
            # likely a regression -- so it is never merged INTO one.
            if cursor.get("merit_awarded") or cursor.get("status") in (
                    "deployed", "implemented"):
                return self._json({"ok": False, "errors": [
                    f"'{canon_id}' has already shipped - a report that matches "
                    f"it is a new story, not a duplicate. Approve it instead."]},
                    400)
            idea.pop("triage", None)
            idea["dupe_of"] = canon_id
            message = f"'{iid}' merged into '{canon_id}'."

        return self._finish_tester_write(ideas, idea, iid, message)

    def _step_write(self, payload):
        """Tick one manual_step's status/kind/tester from a queue panel.

        A bookkeeping write, deliberately narrower than /api/save: it re-reads
        roadmap.yaml, touches exactly one step, and never regenerates or commits.
        The queues are used while you are in the toolset or in the game client,
        one step at a time — round-tripping the whole document from a browser tab
        that has been open all afternoon is how you lose someone else's edit.

        The step's own text is the concurrency token: if it no longer matches,
        something moved underneath us and we refuse rather than tick the wrong row.
        """
        iid = payload.get("id")
        try:
            index = int(payload.get("index"))
        except (TypeError, ValueError):
            return self._json({"ok": False, "errors": ["bad step index"]}, 400)

        data = read_yaml()
        ideas = data.get("ideas") or []
        # Baseline complaints, measured on an untouched parse (`ideas` is about
        # to be mutated in place).
        before = {_err_class(e)
                  for e in validate_document(read_yaml().get("ideas") or [])[0]}
        idea = next((i for i in ideas if i.get("id") == iid), None)
        if idea is None:
            return self._json({"ok": False, "errors": [f"no such idea '{iid}'"]}, 404)
        steps = idea.get("manual_steps") or []
        if not 0 <= index < len(steps):
            return self._json({"ok": False, "stale": True,
                               "message": "That step is gone — reload the queue."},
                              409)
        step = steps[index]
        cur_text = step if isinstance(step, str) else str(step.get("step", ""))
        if payload.get("step") is not None and payload["step"] != cur_text:
            return self._json({"ok": False, "stale": True,
                               "message": ("roadmap.yaml changed underneath this "
                                           "queue — reload before ticking.")}, 409)

        step = normalize_step(step)
        steps[index] = step
        if payload.get("status") in STEP_STATUS:
            step["status"] = payload["status"]
        if payload.get("kind") in GEN.STEP_KINDS:
            step["kind"] = payload["kind"]
        if payload.get("tester") is not None:
            tester = str(payload["tester"]).strip()
            if tester:
                step["tester"] = tester
            else:
                step.pop("tester", None)

        # roadmap.yaml carries some long-standing pipeline complaints (a shipped
        # item whose blocker steps aren't finished). Ticking a step must not be
        # the edit that has to fix them, so only errors this write *introduces*
        # are fatal. Compared with the numbers masked out: "…with 6 unfinished
        # blocker manual_step(s)" becoming "…with 5" is this queue working, not
        # a new problem.
        errors, warnings = validate_document(ideas)
        errors = [e for e in errors if _err_class(e) not in before]
        if errors:
            return self._json({"ok": False, "errors": errors})
        write_document(ideas)
        # The page's merge baseline for THIS idea is now one write out of date.
        # Hand back its new fingerprint so the client can rebase it: without
        # that, the next /api/save posts a baseline claiming the idea is
        # untouched while its in-page copy has moved on, and the merge either
        # reverts this write or raises a phantom conflict.
        # Fingerprint the NORMALIZED idea: /api/data hashes ideas after
        # normalize_ideas(), and a raw parse differs from it (an omitted
        # `blocker: false` is re-added, heights are coerced), so hashing the
        # raw dict here would hand back a baseline that never matches.
        fp_idea = copy.deepcopy(idea)
        normalize_ideas([fp_idea])
        return self._json({"ok": True, "version": yaml_version(),
                           "hashes": {iid: _idea_fingerprint(fp_idea)},
                           "warnings": warnings,
                           "message": f"Updated step {index + 1} of '{iid}'."})

    # ----------------------------------------------------------------
    # The tester lane: three narrow writes gated on `uat`
    # ----------------------------------------------------------------
    # A `tester` has no `edit`, so /api/save and /api/step-status are closed to
    # them at the route table. These are the ONLY ways a tester can change
    # roadmap.yaml, and each one patches a single step (or appends a single
    # comment) rather than round-tripping the document. That is what makes the
    # "UAT fields only" ceiling trustworthy without a per-field filter on
    # /api/save -- see the ROLES comment in bin/roadmap_auth.py.
    #
    # Every player-identifying value written here comes from the caller's bound
    # `player_name`, never from the request body: a name off the wire is a name
    # the caller chose, and these names decide who gets paid merit.

    def _actor_player(self):
        """The in-game player name this session speaks for, or ''."""
        return (getattr(self.user, "player_name", "") or "").strip()

    def _need_actor(self):
        """The error response for an account with no bound player name."""
        return self._json({"ok": False, "errors": [
            "Your account is not bound to an in-game player name, so this "
            "cannot be credited to anyone. Ask the admin to run: "
            f"roadmap-users.py player {self.user.username} \"Your Player Name\""
        ]}, 409)

    def _find_step(self, payload, *, uat_only=True):
        """Locate one manual_step for a tester write.

        Returns (ideas, idea, steps, index, step, error_response). The step's own
        text is the concurrency token, exactly as in _step_write: if it no longer
        matches, something moved underneath us and we refuse rather than write to
        the wrong row.
        """
        blank = (None, None, None, None, None)
        iid = payload.get("id")
        try:
            index = int(payload.get("index"))
        except (TypeError, ValueError):
            return blank + (self._json({"ok": False,
                                        "errors": ["bad step index"]}, 400),)
        data = read_yaml()
        ideas = data.get("ideas") or []
        idea = next((i for i in ideas if i.get("id") == iid), None)
        if idea is None:
            return blank + (self._json({"ok": False,
                                        "errors": [f"no such idea '{iid}'"]}, 404),)
        steps = idea.get("manual_steps") or []
        if not 0 <= index < len(steps):
            return blank + (self._json({"ok": False, "stale": True,
                                        "message": "That step is gone — reload "
                                                   "the queue."}, 409),)
        cur = steps[index]
        cur_text = cur if isinstance(cur, str) else str(cur.get("step", ""))
        if payload.get("step") is not None and payload["step"] != cur_text:
            return blank + (self._json({"ok": False, "stale": True,
                                        "message": ("roadmap.yaml changed "
                                                    "underneath this queue — "
                                                    "reload before writing.")}, 409),)
        step = normalize_step(cur)
        steps[index] = step
        idea["manual_steps"] = steps
        if uat_only and step.get("kind") != "uat":
            return blank + (self._json({"ok": False, "errors": [
                "That step is not a UAT check, so there is nothing to test on "
                "it. Only a step with kind: uat can be claimed or reported on."
            ]}, 403),)
        return ideas, idea, steps, index, step, None

    def _finish_tester_write(self, ideas, idea, iid, message):
        """Validate-narrowly, write, and hand back a rebased fingerprint.

        Same contract as the tail of _step_write: roadmap.yaml carries some
        long-standing pipeline complaints, and a tester recording a result must
        not be the write that has to fix them, so only errors this write
        *introduces* are fatal.
        """
        before = {_err_class(e)
                  for e in validate_document(read_yaml().get("ideas") or [])[0]}
        errors, warnings = validate_document(ideas)
        errors = [e for e in errors if _err_class(e) not in before]
        if errors:
            return self._json({"ok": False, "errors": errors})
        write_document(ideas)
        fp_idea = copy.deepcopy(idea)
        normalize_ideas([fp_idea])
        return self._json({"ok": True, "version": yaml_version(),
                           "hashes": {iid: _idea_fingerprint(fp_idea)},
                           "warnings": warnings, "idea": fp_idea,
                           "message": message})

    def _uat_claim(self, payload):
        """Take (or hand back) a UAT step, so two testers don't duplicate work.

        A claim is not a credit: it says "I am running this", nothing more. The
        unpaid uat_credits entry appears only when a result is actually recorded
        (_uat_result), so the list keeps meaning "did the work" rather than
        "intended to".
        """
        me = self._actor_player()
        if not me:
            return self._need_actor()
        ideas, idea, steps, index, step, err = self._find_step(payload)
        if err:
            return err
        iid = idea.get("id")
        held = (step.get("claimed_by") or "").strip()
        if payload.get("release"):
            if held and held.lower() != me.lower() and not self.user.can("edit"):
                return self._json({"ok": False, "errors": [
                    f"That check is claimed by {held}, not you."]}, 409)
            step.pop("claimed_by", None)
            # Only walk the status back if nobody has recorded anything yet;
            # a released step that was already reported on stays reported on.
            if step.get("status") == "wip" and not step.get("tested_by"):
                step["status"] = "open"
            msg = f"Released step {index + 1} of '{iid}'."
        else:
            # An admin or DM can take a check over -- they are the ones who
            # untangle it when a tester claims something and disappears.
            if held and held.lower() != me.lower() and not self.user.can("edit"):
                return self._json({"ok": False, "errors": [
                    f"{held} has already claimed that check. Ask them, or pick "
                    f"another one."]}, 409)
            step["claimed_by"] = me
            if step.get("status") == "open":
                step["status"] = "wip"
            msg = f"You claimed step {index + 1} of '{iid}'."
        return self._finish_tester_write(ideas, idea, iid, msg)

    def _uat_result(self, payload):
        """Record what actually happened when the check was run.

        Writes the step's result and stamps who/when, and adds an UNPAID
        uat_credits entry for the caller. It never sets `awarded` -- that flag
        records a real meritdb payment and is written only by /api/uat-award,
        which is gated on `merit`. This endpoint is the "submit for review"
        half; the admin's UAT Review panel is the other.
        """
        me = self._actor_player()
        if not me:
            return self._need_actor()
        status = payload.get("status")
        # Deliberately not the whole STEP_STATUS vocabulary: a tester reports
        # what they found, they do not reopen work.
        if status not in ("wip", "failed", "done"):
            return self._json({"ok": False, "errors": [
                "A result must be one of: wip (still checking), failed, done."]}, 400)
        result = str(payload.get("result") or "").strip()[:MAX_RESULT_LEN]
        if status in ("failed", "done") and not result:
            return self._json({"ok": False, "errors": [
                "Say what you saw — a pass or a fail with no notes is not "
                "something the admin can review."]}, 400)
        ideas, idea, steps, index, step, err = self._find_step(payload)
        if err:
            return err
        iid = idea.get("id")
        held = (step.get("claimed_by") or "").strip()
        if held and held.lower() != me.lower() and not self.user.can("edit"):
            return self._json({"ok": False, "errors": [
                f"That check is claimed by {held}. Ask them to release it "
                f"before reporting on it."]}, 409)
        step["claimed_by"] = me
        step["status"] = status
        step["tested_by"] = me
        step["tested_on"] = datetime.now().strftime("%Y-%m-%d")
        if result:
            step["result"] = result
        # The unpaid credit the admin reviews. Matching is case-insensitive for
        # the same reason _uat_write's is: the roster spells names how it likes.
        credits = normalize_uat_credits(idea.get(UAT_FIELD) or [])
        if not any(c.get("player", "").strip().lower() == me.lower()
                   for c in credits):
            credits.append({"player": me, "awarded": False, "date": ""})
        idea[UAT_FIELD] = credits
        return self._finish_tester_write(
            ideas, idea, iid,
            f"Recorded your result on step {index + 1} of '{iid}'. "
            f"The admin reviews it before any merit is paid.")

    def _comment_write(self, payload):
        """Append one note to an idea. Append-only, by design.

        There is no route that edits or deletes a comment, which is precisely
        what makes it safe to hand a tester: the worst they can do to the record
        is add to it. `author` and `date` are stamped here, never posted.
        """
        iid = payload.get("id")
        text = str(payload.get("text") or "").strip()[:MAX_COMMENT_LEN]
        if not text:
            return self._json({"ok": False, "errors": ["Write something first."]}, 400)
        author = self._actor_player() or self.user.label
        data = read_yaml()
        ideas = data.get("ideas") or []
        idea = next((i for i in ideas if i.get("id") == iid), None)
        if idea is None:
            return self._json({"ok": False, "errors": [f"no such idea '{iid}'"]}, 404)
        comments = normalize_comments(idea.get(COMMENTS_FIELD) or [])
        comments.append({"author": author,
                         "date": datetime.now().strftime("%Y-%m-%d"),
                         "text": text})
        idea[COMMENTS_FIELD] = comments
        return self._finish_tester_write(ideas, idea, iid,
                                         f"Added your note to '{iid}'.")

    def _uat_write(self, revoke, payload, ideas, groups, players, epics,
                   warnings):
        """Pay (or take back) one player's UAT credit on one idea.

        Same both-or-neither contract as _merit_write: the meritdb counter and
        the `awarded` flag on that uat_credits entry must agree, so if the YAML
        write fails the merit is immediately reversed.

        Unlike a submitter award this is per-ENTRY, not per-idea: an idea can
        carry several validators and each is paid once. The entry's `awarded`
        flag is the idempotence guard — the same thing MERIT_FLAG is for the
        submitter — so a second click can never pay the same person twice.
        """
        problem = merit_db_problem()
        if problem:
            return self._json({"ok": False, "error": f"merit DB unsafe: {problem}"},
                              code=409)

        iid = payload.get("idea_id") or ""
        who = (payload.get("player") or "").strip()
        idea = next((i for i in ideas if i.get("id") == iid), None)
        if idea is None:
            return self._json({"ok": False,
                               "errors": [f"idea '{iid}' not found in payload"]})
        credits = idea.get(UAT_FIELD) or []
        entry = next((c for c in credits
                      if str(c.get("player", "")).strip().lower() == who.lower()),
                     None)
        if entry is None:
            return self._json({"ok": False,
                               "errors": [f"'{who}' is not a UAT validator on "
                                          f"'{iid}'"]})
        if revoke and not entry.get("awarded"):
            return self._json({"ok": False,
                               "errors": [f"'{who}' has no awarded UAT credit on "
                                          f"'{iid}' to take back"]})
        if not revoke and entry.get("awarded"):
            return self._json({"ok": False,
                               "errors": [f"'{who}' was already paid for "
                                          f"validating '{iid}'"]})

        cdkey = (payload.get("cdkey") or "").strip()
        res = award_merit(who, "", iid, cdkey=cdkey, revoke=revoke, kind="uat")
        if not res.get("ok"):
            # Nothing was paid, so the flag stays as it was; the rest of the
            # form is still saved, exactly as _merit_write does.
            write_document(ideas, groups, players, epics)
            return self._json({
                "ok": False, "warnings": warnings, "version": yaml_version(),
                "matched": res.get("matched"), "reverted": True,
                "errors": [res.get("reason", "merit update failed"),
                           "Your other edits were saved."]})

        if revoke:
            entry.pop("awarded", None)
            entry.pop("date", None)
        else:
            entry["awarded"] = True
            entry["date"] = datetime.now().strftime("%Y-%m-%d")
        try:
            write_document(ideas, groups, players, epics)
        except Exception as e:
            back = award_merit(who, "", iid, cdkey=res.get("cdkey", ""),
                               revoke=not revoke, kind="uat")
            undo = (" Merit change was rolled back."
                    if back.get("ok")
                    else f" MERIT NOT ROLLED BACK: {back.get('reason')}")
            return self._json({"ok": False, "version": yaml_version(),
                               "errors": [f"could not write roadmap.yaml: {e}"
                                          + undo]})
        if res.get("cdkey") and cdkey and who:
            write_merit_alias(who, res["cdkey"])
        return self._json({"ok": True, "warnings": warnings,
                           "version": yaml_version(),
                           "message": res.get("message", "Saved.")})

    def _merit_write(self, revoke, payload, ideas, groups, players, epics,
                     warnings):
        """Pay or take back an idea's merit, and record it in `merit_awarded`.

        This touches NOTHING else about the idea -- in particular not its
        status. Payment used to ride along with the move into `implemented`,
        which made shipping and paying one irreversible decision; they are two
        buttons now, and this endpoint is only ever the paying one.

        The two halves must agree, so either both land or neither does:
          * merit fails  -> the flag is left alone, but the document is still
            written, so every other edit made in the same form survives (the
            roadmap is not the thing that failed).
          * merit lands but the YAML write blows up -> the merit is immediately
            taken back again, so the DB never records a payment the roadmap
            has no memory of.

        Both halves assume the merit DB is the SHARED, cross-season one. That
        is checked here rather than assumed: writing merit into a per-season
        file succeeds, reports success, and is discarded at the next cutover
        (see merit_db_problem).
        """
        problem = merit_db_problem()
        if problem:
            return self._json({"ok": False, "error": f"merit DB unsafe: {problem}"},
                              code=409)

        iid = payload.get("idea_id") or ""
        idea = next((i for i in ideas if i.get("id") == iid), None)
        if idea is None:
            return self._json({"ok": False,
                               "errors": [f"idea '{iid}' not found in payload"]})
        name = (idea.get("player") or "").strip()
        itype = idea.get("type") or ""
        cdkey = (payload.get("cdkey") or "").strip()
        # The flag is the idempotence record: never pay twice, never take back
        # what was never paid. Both are refusals rather than no-ops, because the
        # page only offers the button that is legal -- so either means the two
        # sides disagree and the admin should be told, not quietly humoured.
        if not revoke and idea.get(MERIT_FLAG):
            return self._json({"ok": False,
                               "errors": [f"'{iid}' has already been paid; "
                                          f"revoke it first if it is wrong"]})
        if revoke and not idea.get(MERIT_FLAG):
            return self._json({"ok": False,
                               "errors": [f"'{iid}' is not marked as merit awarded"]})

        res = award_merit(name, itype, iid, cdkey=cdkey, revoke=revoke)
        if not res.get("ok"):
            # The payment did not happen, so the flag must not say it did --
            # the posted array is whatever the browser had, and this endpoint is
            # the only thing allowed to decide that field.
            if not revoke:
                idea.pop(MERIT_FLAG, None)
            write_document(ideas, groups, players, epics)
            return self._json({
                "ok": False, "warnings": warnings, "version": yaml_version(),
                "matched": res.get("matched"), "reverted": not revoke,
                "errors": [res.get("reason", "merit update failed")]
                + ["Your other edits were saved."]})

        if revoke:
            idea.pop(MERIT_FLAG, None)
        else:
            idea[MERIT_FLAG] = True
        try:
            write_document(ideas, groups, players, epics)
        except Exception as e:
            undo = ""
            if res.get("cdkey"):
                back = award_merit(name, itype, iid, cdkey=res["cdkey"],
                                   revoke=not revoke)
                undo = (" Merit change was rolled back."
                        if back.get("ok")
                        else f" MERIT NOT ROLLED BACK: {back.get('reason')}")
            return self._json({"ok": False, "version": yaml_version(),
                               "errors": [f"could not write roadmap.yaml: {e}"
                                          + undo]})
        if res.get("cdkey") and cdkey and name:
            # A hand-picked player teaches the matcher for next time.
            write_merit_alias(name, res["cdkey"])
        return self._json({"ok": True, "warnings": warnings,
                           "version": yaml_version(),
                           "message": res.get("message", "Saved.")})

    def do_GET(self):
        if not self._gate():
            return
        if self.path == "/login" or self.path.startswith("/login?"):
            # Already signed in? Nothing to do here.
            if self.user is not None:
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(200, LOGIN_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/api/me":
            self._json({"ok": True, "me": self.user.public()})
        elif self.path == "/" or self.path.startswith("/index"):
            self._send(200, render_page(self.user).encode("utf-8"),
                       "text/html; charset=utf-8")
        elif self.path == "/status" or self.path.startswith("/status?"):
            self._send(200, SERVER_STATUS.STATUS_PAGE.encode("utf-8"),
                       "text/html; charset=utf-8")
        elif self.path == "/api/status" or self.path.startswith("/api/status?"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self._json(SERVER_STATUS.status_payload(q.get("range", ["24h"])[0],
                                             detail=self.user.can("serverlog")))
        elif self.path == "/monitor" or self.path.startswith("/monitor?"):
            self._send(200, MONITOR_PAGE.encode("utf-8"),
                       "text/html; charset=utf-8")
        elif self.path == "/dupes" or self.path.startswith("/dupes?"):
            # Duplicate review is a workspace tab in the editor now, not a page
            # of its own -- that is what lets its per-idea links open an idea
            # tab beside it instead of reloading / and landing on the board.
            # The route stays as a redirect because the admin has been reaching
            # it by typing this URL since there was never a link to it.
            self.send_response(302)
            self.send_header("Location", "/#dupes")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path.startswith("/api/thread-links"):
            self._json(self._links_payload())
        elif self.path.startswith("/api/dupes"):
            self._json(self._dupes_payload())
        elif self.path.startswith("/api/serverlog"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                tail = max(1, min(2000, int(q.get("tail", ["400"])[0])))
            except ValueError:
                tail = 400
            # All realms at once now (bin/watch-all-servers' web twin), so the
            # per-realm status lives in `realms` and every line carries the tag
            # it came from. MONITOR_PAGE is the only consumer.
            raw = q.get("raw", ["0"])[0] not in ("", "0", "false")
            status, lines = server_log_tail_all(tail, raw=raw)
            self._json({"ok": any(r["ok"] for r in status),
                        "realms": status, "lines": lines})
        elif self.path == "/api/data":
            data = read_yaml()
            ideas = data.get("ideas", []) or []
            # base_hashes is the client's merge baseline. It is computed here,
            # server-side, and the browser only stores and echoes it back — see
            # the fingerprint section above for why it is never hashed in JS.
            normalize_ideas(ideas)
            self._json({"ideas": ideas, "vocab": vocab(data),
                        # A SIDE map, keyed by idea id -- never keys on the
                        # ideas themselves, which the browser posts back verbatim.
                        "environments": environment_map(ideas),
                        "base_hashes": fingerprints(ideas),
                        "base_vocab": vocab_fingerprints(data),
                        "version": yaml_version(),
                        # Who is asking. The page hides controls it may not use;
                        # the server enforces the same rules regardless.
                        "me": self.user.public()})
        elif self.path == "/api/public-data":
            self._json(public_payload(self.user))
        elif self.path.startswith("/api/release-notes"):
            self._release_notes()
        elif self.path == "/api/version":
            self._json({"version": yaml_version()})
        elif self.path.startswith("/api/history"):
            self._json({"ok": True,
                        "rows": AUTH.read_history(auth_db(), self.user.username)})
        elif self.path == "/api/meritplayers":
            # Must precede the /api/merit prefix test below, which would
            # otherwise swallow this path.
            self._json(merit_players())
        elif self.path.startswith("/api/merit"):
            q = urllib.parse.urlparse(self.path).query
            player = urllib.parse.parse_qs(q).get("player", [""])[0]
            self._json(merit_for_player(player))
        elif self.path == "/api/pending":
            self._json(pending_requests())
        elif self.path.startswith("/api/audit/diff"):
            # Covered by the "/api/audit" PREFIX_ROUTES entry, so it inherits
            # the audit_view capability with no ROUTE_CAPS edit.
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self._json(audit_diff(q.get("entry", [""])[0], q.get("idea", [""])[0]))
        elif self.path.startswith("/api/audit"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                days = max(1, min(AUDIT_MAX_DAYS, int(q.get("days", [""])[0])))
            except ValueError:
                days = AUDIT_DAYS
            self._json(recent_audit(days))
        elif self.path.startswith("/api/changes"):
            if REVIEW is None:
                return self._json({"groups": [], "batches": [], "tasks": [],
                                   "total": 0, "pending": 0, "shown": 0,
                                   "unavailable": True})
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            done = q.get("done", ["0"])[0] == "1"
            if q.get("mode", [""])[0] == "compare":
                self._json(REVIEW.compare_payload(show_done=done))
            else:
                self._json(REVIEW.payload(show_done=done, task=q.get("task", [""])[0]))
        elif self.path.startswith("/api/palette"):
            q = urllib.parse.urlparse(self.path).query
            term = urllib.parse.parse_qs(q).get("q", [""])[0]
            self._json(search_palette(term))
        else:
            self._send(404, b"not found", "text/plain")

    def _read_body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > MAX_BODY:
            # The ideas array is genuinely large, but an unbounded read is a
            # remote memory-exhaustion primitive now that this is reachable
            # from outside the LAN.
            raise ValueError(f"request body too large ({n} bytes)")
        raw = self.rfile.read(n) or b""
        # A client that hangs up mid-upload (a closed tab, a sleeping laptop, a
        # tunnel blip) gives a SHORT read, not an error. A save is ~460 KB, so
        # this is the common way for one to arrive broken. Without this check it
        # surfaces as `JSONDecodeError: Expecting ':' delimiter ... char 460849`,
        # which reads like malformed JSON from a buggy client rather than a
        # truncated request from a healthy one. Say what actually happened.
        if len(raw) < n:
            raise ValueError(
                f"incomplete request body: got {len(raw)} of {n} bytes "
                "(client disconnected mid-upload; nothing was saved)")
        return json.loads(raw or b"{}")

    def _csrf_ok(self) -> bool:
        """Reject a cross-site write.

        The session cookie is SameSite=Lax, which already stops this, but Lax
        is one browser default away from being the only thing standing between
        a page the admin happens to visit and a `git push`. Two cheap belts:

        * Require JSON. A cross-origin <form> can only send text/plain,
          multipart/form-data or urlencoded — never application/json without a
          preflight, which this server never approves. _read_body used to parse
          any body regardless of its declared type, which made that gap real.
        * Honour Sec-Fetch-Site / Origin when the browser sends them.
        """
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return False
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site and site not in ("same-origin", "same-site", "none"):
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            host = (self.headers.get("Host") or "").strip()
            forwarded = (self.headers.get("X-Forwarded-Host") or "").strip()
            allowed = {h.lower() for h in (host, forwarded) if h}
            if urllib.parse.urlparse(origin).netloc.lower() not in allowed:
                return False
        return True

    def _do_login(self):
        ip = self.client_ip()
        try:
            payload = self._read_body()
        except Exception:
            return self._json({"ok": False, "message": "Bad request."}, 400)
        username = str(payload.get("username") or "").strip().lower()
        password = str(payload.get("password") or "")
        conn = auth_db()

        if AUTH.user_count(conn) == 0:
            # Nothing to log in to yet. Say so plainly rather than let the
            # operator conclude they have forgotten a password that was never set.
            return self._json({"ok": False, "setup": True,
                               "message": AUTH.bootstrap_hint()}, 503)

        wait = AUTH.throttle_check(ip, username)
        if wait:
            AUTH.audit(conn, "login.throttled", username=username, ip=ip,
                       detail=f"{wait}s remaining")
            mins = max(1, wait // 60)
            return self._json({"ok": False, "message":
                               f"Too many failed attempts. Try again in about "
                               f"{mins} minute{'s' if mins != 1 else ''}."}, 429)

        user = AUTH.authenticate(conn, username, password)
        if user is None:
            AUTH.throttle_fail(ip, username)
            AUTH.audit(conn, "login.fail", username=username, ip=ip)
            # One message for every failure mode: no username oracle.
            return self._json({"ok": False,
                               "message": "Incorrect username or password."}, 401)

        AUTH.throttle_clear(ip, username)
        token = AUTH.create_session(conn, user.username, ip=ip,
                                    user_agent=self.headers.get("User-Agent", ""))
        AUTH.audit(conn, "login.ok", user=user, ip=ip)
        AUTH.purge_expired_sessions(conn)
        return self._json({"ok": True, "me": user.public()},
                          extra=self._set_cookie(token))

    def _do_logout(self):
        token = self._cookies().get(AUTH.SESSION_COOKIE, "")
        if token:
            AUTH.revoke_session(auth_db(), token)
        AUTH.audit(auth_db(), "logout", user=self.user, ip=self.client_ip())
        return self._json({"ok": True}, extra=self._set_cookie("", clear=True))

    def do_POST(self):
        """Serialize every POST that can write roadmap.yaml.

        The lock is held for the whole read→merge→validate→write cycle, closing
        the window in which an external write could land between the read a
        merge was computed from and the os.replace() that commits it.
        """
        if not self._csrf_ok():
            return self._json({"ok": False, "errors": [
                "Request rejected: this endpoint only accepts same-origin JSON."]},
                403)
        if not self._gate():
            return
        # Nothing may inherit the previous request's audit entry: threads are
        # reused, and a stale id would file this write's diff under someone
        # else's line in the audit table.
        arm_audit_diff(None)
        path = urllib.parse.urlparse(self.path or "/").path
        if path == "/api/login":
            return self._do_login()
        if path == "/api/logout":
            return self._do_logout()
        try:
            # None of these touch roadmap.yaml, so none of them needs the lock
            # -- and a history write in particular must never queue behind a
            # 60-second publish, since it happens on every single click.
            if self.path in ("/api/palette/refresh", "/api/changes/action",
                             "/api/history", "/api/history/clear"):
                return self._do_POST_locked()
            with yaml_lock(timeout=60.0):
                return self._do_POST_locked()
        except TimeoutError as e:
            return self._json({"ok": False, "errors": [f"roadmap.yaml is busy: {e}"]},
                              503)
        except Exception:
            # Never let an unhandled exception kill the connection: the browser
            # reports that only as a bare "NetworkError", with the real cause
            # buried in the service journal. Hand back the traceback's last line
            # so the banner names what actually broke.
            tb = traceback.format_exc()
            print(tb, file=sys.stderr)
            last = tb.strip().splitlines()[-1]
            # The detail is for the person who can act on it. An unauthenticated
            # caller gets the fact of the failure and nothing about the internals.
            detail = ([f"server error handling {self.path}: {last}",
                       "Nothing was written. The full traceback is in the service "
                       "log (journalctl --user -u roadmap-editor)."]
                      if self.user is not None
                      else ["Server error. Nothing was written."])
            return self._json({"ok": False, "errors": detail}, 500)

    def _audit_write(self, detail: str = "") -> None:
        """Record one mutating request against the caller.

        Logged at the point the request is accepted rather than after it
        succeeds: a write that then failed validation is exactly as interesting
        to a later reader as one that landed, and threading a log call through
        every return site in this method would be a lot of edits for a worse
        record. Refusals are logged separately as denied.* entries.
        """
        action = AUDITED.get(urllib.parse.urlparse(self.path or "").path)
        if action:
            audit_id = AUTH.audit(auth_db(), action, user=self.user,
                                  ip=self.client_ip(), detail=detail)
            # Every mutating route reaches roadmap.yaml through write_document(),
            # so arming here covers save/regenerate/publish, both merit pairs and
            # the queue's step tick without instrumenting each of their several
            # write call sites -- and covers the next route added for free.
            arm_audit_diff(audit_id)

    def _do_POST_locked(self):
        # Navigation history. Deliberately absent from AUDITED: "opened the UAT
        # queue" in the audit log would bury the writes the log exists for.
        if self.path == "/api/history":
            body = self._read_body()
            AUTH.record_visit(auth_db(), self.user.username,
                              str(body.get("kind") or ""),
                              str(body.get("ref") or ""),
                              str(body.get("title") or ""),
                              str(body.get("route") or ""))
            return self._json({"ok": True})
        if self.path == "/api/history/clear":
            AUTH.clear_history(auth_db(), self.user.username)
            return self._json({"ok": True})
        # Palette-map refresh needs no body/validation: rerun the standalone
        # generator and hand back its summary. Never touches the roadmap or git.
        if self.path == "/api/palette/refresh":
            self._audit_write()
            ok, output = refresh_palette_map()
            return self._json({"ok": ok, "output": output,
                               "built": load_palette_map()["built"],
                               "message": ("Palette map rebuilt."
                                           if ok else "Palette map refresh FAILED.")})
        if self.path == "/api/changes/action":
            if REVIEW is None:
                return self._json({"ok": False,
                                   "message": "the bin/llm harness is not installed"})
            try:
                body = self._read_body()
            except Exception as e:
                return self._json({"ok": False, "message": f"bad request: {e}"}, 400)
            self._audit_write(f"{body.get('action', '?')} "
                              f"{body.get('id') or body.get('group') or ''}".strip())
            return self._json(REVIEW.act(body))
        if self.path == "/api/dupes/action":
            try:
                payload = self._read_body()
            except Exception as e:
                return self._json({"ok": False, "errors": [f"bad request: {e}"]}, 400)
            self._audit_write(f"{payload.get('id')} -> {payload.get('verdict')}")
            return self._dupes_write(payload)
        if self.path == "/api/step-status":
            try:
                payload = self._read_body()
            except Exception as e:
                return self._json({"ok": False, "errors": [f"bad request: {e}"]}, 400)
            self._audit_write(f"{payload.get('id')} step #{payload.get('index')} "
                              f"-> {payload.get('status')}")
            return self._step_write(payload)
        if self.path in ("/api/thread-links", "/api/thread-links/action"):
            try:
                payload = self._read_body()
            except Exception as e:
                return self._json({"ok": False, "errors": [f"bad request: {e}"]}, 400)
            if self.path == "/api/thread-links":
                # nwnbot uploading a fresh set of proposals. MERGED, never
                # replaced: a verdict is the admin's work and lives only here,
                # so a wholesale overwrite silently discards every "none of
                # these" they have given. (It did exactly that once: a re-run
                # mid-review threw away sixteen dismissals, which had to be
                # rebuilt from the audit log.) A link survives an overwrite
                # because it is recomputed from `discord` in roadmap.yaml; a
                # dismissal has nowhere else to live.
                fresh = list(payload.get("proposals") or [])
                kept = {str(r.get("thread_id")): r
                        for r in (read_links().get("proposals") or [])
                        if r.get("verdict")}
                merged = 0
                for row in fresh:
                    old_row = kept.get(str(row.get("thread_id")))
                    if not old_row:
                        continue
                    for key in ("verdict", "verdict_by", "verdict_at"):
                        if old_row.get(key) is not None:
                            row[key] = old_row[key]
                    merged += 1
                write_links({"generated": str(payload.get("generated") or ""),
                             "model": str(payload.get("model") or ""),
                             "proposals": fresh})
                self._audit_write(f"thread-links x{len(fresh)} "
                                  f"({merged} verdict(s) kept)")
                return self._json({"ok": True, "kept": merged,
                                   "message": f"proposals stored; {merged} "
                                              f"existing verdict(s) kept."})
            self._audit_write(f"{payload.get('thread_id')} link "
                              f"{payload.get('action')} {payload.get('idea_id') or ''}")
            return self._links_write(payload)
        if self.path == "/api/discord-request":
            try:
                payload = self._read_body()
            except Exception as e:
                return self._json({"ok": False, "errors": [f"bad request: {e}"]}, 400)
            self._audit_write(f"{payload.get('id')} discord "
                              f"{payload.get('action')}")
            return self._discord_request_write(payload)
        if self.path == "/api/idea-approve":
            try:
                payload = self._read_body()
            except Exception as e:
                return self._json({"ok": False, "errors": [f"bad request: {e}"]}, 400)
            self._audit_write(f"{payload.get('id')} {payload.get('action')}"
                              + (f" -> {payload.get('dupe_of')}"
                                 if payload.get("dupe_of") else ""))
            return self._approve_write(payload)
        if self.path in ("/api/uat-claim", "/api/uat-result", "/api/idea-comment"):
            try:
                payload = self._read_body()
            except Exception as e:
                return self._json({"ok": False, "errors": [f"bad request: {e}"]}, 400)
            if self.path == "/api/uat-claim":
                self._audit_write(f"{payload.get('id')} step #{payload.get('index')}"
                                  f" {'released' if payload.get('release') else 'claimed'}")
                return self._uat_claim(payload)
            if self.path == "/api/uat-result":
                self._audit_write(f"{payload.get('id')} step #{payload.get('index')}"
                                  f" result -> {payload.get('status')}")
                return self._uat_result(payload)
            self._audit_write(f"{payload.get('id')} comment")
            return self._comment_write(payload)
        try:
            payload = self._read_body()
        except Exception as e:
            return self._json({"ok": False, "errors": [f"bad request: {e}"]}, 400)
        ideas = payload.get("ideas", [])
        groups = payload.get("groups")
        players = payload.get("players")
        epics = payload.get("epics")
        base_version = payload.get("base_version")
        base_hashes = payload.get("base_hashes")
        force = bool(payload.get("force"))
        # Normalize before anything compares these ideas to what is on disk —
        # the disk copy is already in stored form (see normalize_ideas).
        normalize_ideas(ideas, groups)
        # Anti-clobber. The file changing on disk is NOT by itself a conflict:
        # an agent editing some other item is the common case, and refusing the
        # write there is what forced the admin to reload and redo their edits.
        # So when the client sent a fingerprint baseline we three-way merge, and
        # only a genuine same-idea collision is reported as a conflict.
        if (base_version is not None and not force
                and base_version != yaml_version()):
            disk = read_yaml()
            disk_ideas = disk.get("ideas") or []
            if not isinstance(base_hashes, dict):
                # An old tab with no baseline: nothing to merge against, so fall
                # back to the original all-or-nothing prompt.
                return self._json({
                    "ok": False, "conflict": True, "version": yaml_version(),
                    "message": ("roadmap.yaml changed on disk since you opened "
                                "it (external edit detected). Reload to pull "
                                "those changes, or Force save to overwrite "
                                "them.")})
            normalize_ideas(disk_ideas)
            merged, overlap = merge_ideas(base_hashes, ideas, disk_ideas)
            if overlap:
                names = ", ".join(overlap[:5]) + ("…" if len(overlap) > 5 else "")
                return self._json({
                    "ok": False, "conflict": True, "version": yaml_version(),
                    "overlap": overlap,
                    "message": (f"roadmap.yaml changed on disk and the same "
                                f"item(s) were edited on both sides: {names}. "
                                f"Reload to pull those changes, or Force save "
                                f"to overwrite them.")})
            ideas = merged
            # Same rule for the small vocab blocks: one the client did not touch
            # must come from disk, not from its stale copy, or the merge would
            # silently revert an external edit to the group/player/epic lists.
            base_vocab = payload.get("base_vocab") or {}
            disk_vocab = vocab(disk)
            posted = {"groups": groups, "players": players, "epics": epics}
            for key in ("groups", "players", "epics"):
                if posted[key] is None:
                    continue
                unchanged_by_us = (base_vocab.get(key) ==
                                   block_fingerprint(posted[key]))
                if unchanged_by_us:
                    posted[key] = disk_vocab.get(key) or []
            groups, players, epics = (posted["groups"], posted["players"],
                                      posted["epics"])
        errors, warnings = validate_document(ideas, groups, players, epics)
        if errors:
            return self._json({"ok": False, "errors": errors, "warnings": warnings})

        # Route gating is not enough here. The page posts the ENTIRE ideas array
        # on every save, and the write path below stores what it is given — so
        # without this a role that cannot reach /api/award could still promote
        # an item to `implemented`, or set merit_awarded, through /api/save.
        # Read the on-disk document for the comparison: we hold yaml_lock, so
        # this is the same state the write is about to replace.
        if self.path in DOCUMENT_WRITES:
            disk_ideas = read_yaml().get("ideas") or []
            normalize_ideas(disk_ideas)
            # Needs both sides, which is why it is here rather than in
            # validate_document(): the cap applies to a title being written,
            # never to one already in the file. See validate_title_lengths.
            too_long = validate_title_lengths(ideas, disk_ideas)
            if too_long:
                return self._json({"ok": False, "errors": too_long,
                                   "warnings": warnings,
                                   "version": yaml_version()})
            denied = AUTH.enforce_idea_permissions(
                self.user.caps, ideas, disk_ideas, status_label=status_label)
            if denied:
                AUTH.audit(auth_db(), "denied.field", user=self.user,
                           ip=self.client_ip(),
                           detail=f"{self.path}: {denied[0]}")
                return self._json({"ok": False, "errors": denied,
                                   "warnings": warnings,
                                   "version": yaml_version()}, 403)
            self._audit_write(changed_summary(ideas, disk_ideas))
        else:
            self._audit_write(str(payload.get("idea_id") or ""))

        if self.path == "/api/save":
            write_document(ideas, groups, players, epics)
            return self._json({"ok": True, "warnings": warnings,
                               "version": yaml_version(),
                               "message": "Saved roadmap.yaml."})
        if self.path in ("/api/award", "/api/revoke"):
            return self._merit_write(self.path == "/api/revoke", payload, ideas,
                                     groups, players, epics, warnings)
        if self.path in ("/api/uat-award", "/api/uat-revoke"):
            return self._uat_write(self.path == "/api/uat-revoke", payload, ideas,
                                   groups, players, epics, warnings)
        if self.path == "/api/regenerate":
            write_document(ideas, groups, players, epics)
            stamp = stamp_as_of()
            ok, output = regenerate()
            return self._json({"ok": ok, "warnings": warnings, "output": output,
                               "version": yaml_version(),
                               "message": (f"Saved + regenerated Roadmap.html (as of {stamp})."
                                           if ok else "Regenerate FAILED.")})
        if self.path == "/api/publish":
            write_document(ideas, groups, players, epics)
            stamp = stamp_as_of()
            steps: list[str] = [f"Stamped as of {stamp}."]
            ok, output = regenerate()
            if output:
                steps.append(output)
            if not ok:
                return self._json({"ok": False, "warnings": warnings,
                                   "version": yaml_version(),
                                   "output": "\n".join(steps),
                                   "message": "Regenerate FAILED — not published."})
            pub_ok, pub_msg = publish_roadmap_to_docs()
            steps.append(pub_msg)
            if not pub_ok:
                return self._json({"ok": False, "warnings": warnings,
                                   "version": yaml_version(),
                                   "output": "\n".join(steps),
                                   "message": "Publish FAILED."})
            # Sync the in-game Recent Updates sign DB. Non-fatal: a DB failure
            # must never block the wiki publish/push.
            try:
                _, db_msg = sync_recent_updates_db(ideas, groups, epics)
            except Exception as e:
                db_msg = f"DB sync FAILED (wiki still published): {e}"
            steps.append(db_msg)
            git_ok, git_msg = git_publish()
            steps.append(git_msg)
            # And into the LIVE season's wiki, so a player sees the change on
            # homerslotr.com now rather than at the next promotion. Non-fatal
            # for the same reason the DB sync is: this realm's publish already
            # succeeded, and a second repo's problem must not report it as
            # failed. Its own message says what happened.
            try:
                live_ok, live_msg = publish_to_live_realm(roadmap_body())
            except Exception as e:
                live_ok, live_msg = False, f"live realm publish FAILED: {e}"
            steps.append(live_msg)
            if git_ok:
                message = ("Published to wiki + pushed to git."
                           if live_ok else
                           "Published here; the LIVE wiki did NOT update — see output.")
            else:
                message = "Publish/push FAILED."
            return self._json({"ok": git_ok, "warnings": warnings,
                               "version": yaml_version(),
                               "output": "\n".join(steps),
                               "message": message})
        return self._json({"ok": False, "errors": ["unknown endpoint"]}, 404)


# --------------------------------------------------------------------------
# Browser UI (single inline page, no build step, no external deps)
# --------------------------------------------------------------------------
# Live server-log monitor — the web equivalent of `bin/watch-all-servers`, and
# filtered by the same blocklist (bin/server-log-noise.txt), so the two monitors
# never disagree about what a clean log looks like. Black terminal-style page
# that polls /api/serverlog and rides through restarts. Every realm on the box
# is interleaved into one chronological stream, each line tagged and coloured by
# realm; the realm checkboxes filter client-side, "show all" re-fetches with the
# noise filter off.
# The duplicate review page. Reads /api/dupes, writes through
# /api/dupes/action. Deliberately its own page rather than a panel in the
# editor: the suggestions are a machine's opinion with a shelf life, and the
# whole feature is meant to be removable by deleting one route table entry, one
# sidecar file and this constant.
MONITOR_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Server Monitor — Homer's LotR</title>
<style>
  html, body { margin:0; height:100%; background:#000; color:#c8c8c8;
    font:13px/1.5 ui-monospace, "SF Mono", Menlo, Consolas, monospace; }
  #bar { position:sticky; top:0; display:flex; align-items:center; gap:14px;
    padding:8px 14px; background:#0a0a0a; border-bottom:1px solid #1e1e1e;
    flex-wrap:wrap; }
  #bar h1 { margin:0; font-size:13px; font-weight:600; color:#9ecbff;
    letter-spacing:.02em; }
  label { color:#7d7d7d; cursor:pointer; white-space:nowrap; }
  .realm { display:inline-flex; align-items:center; gap:5px; }
  .realm .dot::before { content:"●"; }
  .realm .dot.up { color:#3fb950; } .realm .dot.down { color:#f85149; }
  /* Deliberately louder than the liveness dot: a realm serving players off an
     empty directory is worse than one that is simply down. */
  .realm .storagewarn { margin-left:4px; padding:0 4px; border-radius:3px;
                        background:#f85149; color:#fff; font-size:11px;
                        font-weight:700; letter-spacing:.02em; cursor:help; }
  #err { color:#f85149; }
  #log { padding:12px 14px; }
  /* One row per line: time, tag, message. The realm colour is set inline from
     the API so the terminal monitor and this page never drift apart. */
  .ln { display:flex; gap:8px; white-space:pre-wrap; word-break:break-word;
        border-left:2px solid transparent; padding-left:6px; }
  .ln .t { color:#4d4d4d; flex:none; }
  .ln .g { flex:none; font-weight:600; }
  .ln .m { flex:1 1 auto; }
  /* Severity is a stripe + weight, never a text colour — the text colour is
     already carrying which realm the line came from. */
  .ln.err   { border-left-color:#f85149; font-weight:600; }
  .ln.warn  { border-left-color:#d29922; font-weight:600; }
  .ln.join  { border-left-color:#3fb950; }
  .ln.leave { border-left-color:#d29922; }
  .ln.dm    { border-left-color:#9ecbff; }
</style></head>
<body>
  <div id="bar">
    <h1>Homer's LotR — Server Monitor (all realms)</h1>
    <span id="realms">connecting…</span>
    <span id="err"></span>
    <label style="margin-left:auto"
           title="Show every line the servers print, including the ~95% of
boilerplate the blocklist in bin/server-log-noise.txt normally hides.">
      <input type="checkbox" id="raw"> show all</label>
    <label><input type="checkbox" id="auto" checked>
      auto-scroll</label>
  </div>
  <div id="log">Loading server logs…</div>
<script>
const logEl = document.getElementById('log');
const realmsEl = document.getElementById('realms');
const errEl = document.getElementById('err');
const autoEl = document.getElementById('auto');
const rawEl = document.getElementById('raw');
const esc = s => s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
// Which realms are shown. Survives polls; a realm seen for the first time
// defaults to visible.
const shown = {};
let colors = {}, tagW = 3;
// Signatures of what is already on screen. A poll that changes nothing must not
// touch the DOM at all: rewriting innerHTML every 3s threw away the reader's
// text selection and (with the old unconditional scrollTo) yanked the view back
// to the bottom while they were reading something further up.
let lastLogSig = null, lastBarSig = null, firstPaint = true, forceBottom = false;

// The server's own severity letter beats guessing from the words; W/E lines are
// also the ones the noise filter never drops, so they should look different.
// Largest scrollY the document allows. body vs documentElement disagree
// depending on the `height:100%` above, so take whichever is taller.
const maxScroll = () => Math.max(document.documentElement.scrollHeight,
                                 document.body.scrollHeight) - window.innerHeight;

function severity(line, sev) {
  if (sev === 'E') return 'err';
  if (sev === 'W') return 'warn';
  if (/error|exception|fail|traceback/i.test(line)) return 'err';
  if (/join|enter|added to|logged in|connect/i.test(line)) return 'join';
  if (/leav|left|remov|drop|disconnect|logout/i.test(line)) return 'leave';
  if (/\bDM\b|dungeon master/i.test(line)) return 'dm';
  return '';
}

function renderBar(realms) {
  // Rebuilding the checkboxes on every tick steals focus mid-click.
  // r.storage is part of the signature: a realm whose bind mount vanished must
  // redraw even though its tag/colour/liveness are unchanged.
  const sig = JSON.stringify(realms.map(r => [r.tag, r.ok, r.color, r.label, r.storage]));
  if (sig === lastBarSig) return;
  lastBarSig = sig;
  realmsEl.innerHTML = realms.map(r => {
    if (!(r.tag in shown)) shown[r.tag] = true;
    // A running container on an empty directory is the failure this flags:
    // "up" alone would be a misleading green light. Only an actual fault is
    // shown -- "n/a" is a realm deliberately hosted on the HDD, not a problem.
    const bad = r.storage === 'fault';
    const warn = bad
      ? `<span class="storagewarn" title="SSD bind mount missing — this realm is`
        + ` NOT on its real data (no servervault, no campaign DBs). See`
        + ` bin/season-volumes.sh.">⚠ STORAGE</span>`
      : '';
    return `<span class="realm" title="${esc(r.label)} — ${esc(r.container)}">`
      + `<span class="dot ${r.ok ? 'up' : 'down'}"></span>`
      + `<label><input type="checkbox" data-tag="${esc(r.tag)}"`
      + `${shown[r.tag] ? ' checked' : ''}> `
      + `<span style="color:${esc(r.color)};font-weight:600">${esc(r.tag)}</span>`
      + `</label>${warn}</span>`;
  }).join(' ');
  realmsEl.querySelectorAll('input[data-tag]').forEach(cb => {
    cb.onchange = () => { shown[cb.dataset.tag] = cb.checked; applyFilter(); };
  });
}

function applyFilter() {
  logEl.querySelectorAll('.ln').forEach(el => {
    const t = el.dataset.tag;
    el.style.display = (!t || shown[t] !== false) ? '' : 'none';
  });
}

async function poll() {
  try {
    const r = await fetch('/api/serverlog?tail=600'
                          + (rawEl.checked ? '&raw=1' : ''), {cache:'no-store'});
    // An expired session here would otherwise render as a silent stall.
    if (r.status === 401){ location.href = '/login'; return; }
    if (r.status === 403){
      errEl.textContent = 'Your role does not have access to the server log.';
      return;
    }
    const d = await r.json();
    colors = {}; tagW = 3;
    (d.realms || []).forEach(x => { colors[x.tag] = x.color;
                                    tagW = Math.max(tagW, x.tag.length); });
    renderBar(d.realms || []);
    errEl.textContent = (d.realms || []).length ? '' : 'no realms found';
    // Was the reader parked at the tail? Measure BEFORE the DOM changes, with
    // the same metric the scroll below uses, so "at the bottom" and "go to the
    // bottom" can't disagree. 4px of slack absorbs sub-pixel layout and zoom.
    // Scrolling back down silently re-arms following; scrolling up disarms it.
    const atBottom = window.scrollY >= maxScroll() - 4;
    const html = (d.lines || []).map(l => {
      const tag = (l.tag || '').padEnd(tagW);
      const col = colors[l.tag] || '#c8c8c8';
      const sev = severity(l.text || '', l.sev || '');
      return `<div class="ln ${sev}" data-tag="${esc(l.tag || '')}">`
        + `<span class="t">${esc(l.time || '')}</span>`
        + `<span class="g" style="color:${esc(col)}">${l.tag ? '[' + esc(tag) + ']' : ''}</span>`
        + `<span class="m" style="color:${esc(col)}">${esc(l.text || '')}</span></div>`;
    }).join('');
    if (html === lastLogSig && !forceBottom) return;   // nothing new happened
    lastLogSig = html;
    logEl.innerHTML = html;
    applyFilter();
    // Jump to the bottom only when there is no reading position to protect:
    // the first paint, or a "show all" flip that replaced the whole buffer.
    if (firstPaint || forceBottom || (autoEl.checked && atBottom)) {
      window.scrollTo(0, maxScroll());
    }
    firstPaint = false; forceBottom = false;
  } catch (e) {
    errEl.textContent = 'monitor unreachable';
  }
}
poll();
// don't make the admin wait out the interval, and land at the tail afterwards
rawEl.onchange = () => { forceBottom = true; poll(); };
setInterval(poll, 3000);
</script>
</body></html>"""


def render_page(user) -> str:
    """PAGE with the signed-in user's capabilities stamped into it.

    The page used to be served byte-identical to every role, so the browser did
    not learn what it was allowed to do until /api/data came back -- and painted
    the full admin toolbar in the meantime. Stamping `me` here makes the chrome
    right in the first frame.

    The `<` escape is not optional: display_name and player_name are free text an
    admin types, and a "</script>" in either would otherwise close this tag and
    put the rest of the JSON into the document as markup. This is presentation
    data only -- ROUTE_CAPS still decides what the account may actually call.
    """
    blob = json.dumps(user.public()).replace("<", "\\u003c")
    return (PAGE.replace("/*__ME_JSON__*/null", blob, 1)
                .replace("/*__MAX_TITLE_LEN__*/100", str(MAX_TITLE_LEN), 1))


LOGIN_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in — Roadmap Editor</title>
<style>
  :root { --bg:#1e2127; --panel:#272b33; --ink:#e6e6e6; --mut:#9aa3af;
          --line:#3a3f4a; --accent:#6ea8fe; --err:#ff6b6b; }
  * { box-sizing:border-box; }
  body { margin:0; font:14px/1.45 system-ui,sans-serif; background:var(--bg);
         color:var(--ink); min-height:100vh; display:flex; align-items:center;
         justify-content:center; padding:20px; }
  form { background:var(--panel); border:1px solid var(--line); border-radius:10px;
         padding:26px 24px; width:100%; max-width:340px; }
  h1 { font-size:17px; margin:0 0 2px; }
  .sub { color:var(--mut); font-size:12px; margin:0 0 18px; }
  label { display:block; margin:12px 0 4px; color:var(--mut); font-size:12px; }
  input { width:100%; padding:9px 10px; background:var(--bg); color:var(--ink);
          border:1px solid var(--line); border-radius:6px; font:inherit; }
  input:focus { outline:none; border-color:var(--accent); }
  button { width:100%; margin-top:18px; padding:9px; border-radius:6px;
           border:1px solid var(--accent); background:var(--accent); color:#12161c;
           font:inherit; font-weight:600; cursor:pointer; }
  button:disabled { opacity:.6; cursor:default; }
  #msg { margin-top:14px; color:var(--err); font-size:12px; white-space:pre-wrap;
         display:none; }
  #msg.show { display:block; }
  .foot { margin-top:16px; color:var(--mut); font-size:11px; line-height:1.5; }
</style></head><body>
<form id="f" autocomplete="on">
  <h1>Roadmap Editor</h1>
  <p class="sub">Homer&rsquo;s LotR &mdash; dev roadmap &amp; merit backlog</p>
  <label for="u">Username</label>
  <input id="u" name="username" autocomplete="username" autocapitalize="none"
         autocorrect="off" spellcheck="false" required autofocus>
  <label for="p">Password</label>
  <input id="p" name="password" type="password" autocomplete="current-password" required>
  <button id="go" type="submit">Sign in</button>
  <div id="msg"></div>
  <p class="foot">Accounts are created on the server by the administrator.
     There is no self-service signup or password reset.</p>
</form>
<script>
const msg = document.getElementById('msg');
const go  = document.getElementById('go');
document.getElementById('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  msg.classList.remove('show');
  go.disabled = true; go.textContent = 'Signing in…';
  let res;
  try {
    const r = await fetch('/api/login', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({username: document.getElementById('u').value,
                            password: document.getElementById('p').value})});
    res = await r.json();
  } catch (err) {
    res = {ok:false, message:'Could not reach the server. Is it running?'};
  }
  // Carry the fragment through the login round-trip. A signed-out deep link
  // arrives here as `/login#idea-<id>` (the browser keeps the fragment across
  // the 302 from `/`), and sending the admin to a bare `/` would drop the very
  // thing they clicked. Only `#`-routes are echoed, so this can never redirect
  // off-site.
  if (res.ok){
    const h = String(location.hash || '');
    location.href = '/' + (/^#[A-Za-z0-9_:-]+$/.test(h) ? h : '');
    return;
  }
  go.disabled = false; go.textContent = 'Sign in';
  document.getElementById('p').value = '';
  document.getElementById('p').focus();
  msg.textContent = res.message || 'Sign-in failed.';
  msg.classList.add('show');
});
</script>
</body></html>
"""


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Roadmap / Merit Backlog Editor</title>
<style>
  :root { --bg:#1e2127; --panel:#272b33; --ink:#e6e6e6; --mut:#9aa3af;
          --line:#3a3f4a; --accent:#6ea8fe; --warn:#e6b800; --err:#ff6b6b;
          --ok:#5cd6a0; }
  * { box-sizing:border-box; }
  /* ---- Workspace shell -------------------------------------------------
     A ServiceNow-style workspace: a NAVIGATOR of one-link-per-line on the
     left, and a main area of in-app tabs. The old shape was a single 380px
     column carrying the external links, the view toggle, eleven filter
     controls, sixteen buttons, the who-bar AND the scrolling idea list — the
     list ended up so far down the page that reading it needed browser zoom.

     Collapsing does NOT swap in a second copy of the navigator. `grid-template`
     restacks the very same <nav> element into a horizontal strip above the tab
     bar, so there is one set of links, one set of data-cap attributes and one
     set of handlers however it is displayed. */
  body { margin:0; font:14px/1.45 system-ui,sans-serif; background:var(--bg);
         color:var(--ink); height:100vh; overflow:hidden;
         display:grid; grid-template-columns:var(--navw,260px) 5px 1fr;
         grid-template-rows:1fr;
         grid-template-areas:"nav drag ws"; }
  body.nav-collapsed { grid-template-columns:1fr;
                       grid-template-rows:auto 1fr;
                       grid-template-areas:"nav" "ws"; }
  h1 { font-size:15px; margin:0 0 8px; }
  #nav { grid-area:nav; border-right:1px solid var(--line); min-width:0;
         display:flex; flex-direction:column; overflow:hidden; }
  #navdrag { grid-area:drag; cursor:col-resize; background:var(--line);
             opacity:0.35; }
  #navdrag:hover, #navdrag.dragging { opacity:1; background:var(--accent); }
  body.nav-collapsed #navdrag { display:none; }
  #workspace { grid-area:ws; display:flex; flex-direction:column;
               min-width:0; min-height:0; }
  #panes { flex:1; overflow:auto; padding:14px 18px; min-height:0;
           display:flex; flex-direction:column; }
  /* The pane fills the workspace so the board's lanes can scroll inside
     themselves; a taller pane (a long idea form) simply grows and #panes
     scrolls, which is what keeps the sticky #formbar working. */
  .pane { flex:1 0 auto; min-height:0; display:flex; flex-direction:column; }
  .pad { padding:12px 14px; }
  #list { overflow:auto; flex:1; }
  .row { padding:8px 14px; border-bottom:1px solid var(--line); cursor:pointer; }
  .row:hover { background:#2d323b; }
  .row.sel { background:#33405a; }
  .row .t { display:block; }
  .row .meta { color:var(--mut); font-size:12px; }
  .badge { display:inline-block; padding:1px 7px; border-radius:10px; font-size:11px;
           background:#3a3f4a; color:#cfd6e0; }
  .badge.shipped,.badge.awarded { background:#26543f; color:#bdf0d6; }
  .badge.wip { background:#3a4a66; color:#cfe0ff; }
  .badge.soon { background:#34405c; color:#c4d3f0; }
  .badge.later { background:#3c4150; color:#c7cdde; }
  .badge.planned { background:#4a4636; color:#f0e6bd; }
  .badge.unlikely { background:#33363d; color:#9aa3af; }
  .badge.confirmed,.badge.implemented { background:#503a4f; color:#f0cfe6; }
  .tbadge { display:inline-block; padding:1px 7px; border-radius:10px; font-size:11px;
            border:1px solid transparent; }
  .tbadge.defect      { background:#4a2626; color:#f0b8b8; border-color:#7a3a3a; }
  .tbadge.enhancement { background:#23364f; color:#b8d2f0; border-color:#36567a; }
  .tbadge.exploit     { background:#3c2a4f; color:#d8b8f0; border-color:#5c3a7a; }
  .tbadge.uat         { background:#1f4038; color:#b0e6d4; border-color:#2f6455; }
  label { display:block; margin:10px 0 3px; color:var(--mut); font-size:12px; }
  input,select,textarea { width:100%; padding:7px 9px; background:var(--panel);
           color:var(--ink); border:1px solid var(--line); border-radius:6px;
           font:inherit; }
  textarea { min-height:64px; resize:vertical; }
  /* Rich-text notes widget */
  .tabs { display:flex; gap:4px; margin:10px 0 0; }
  .tab { padding:5px 12px; font-size:12px; background:var(--panel); color:var(--mut);
         border:1px solid var(--line); border-bottom:none; border-radius:6px 6px 0 0;
         cursor:pointer; width:auto; }
  .tab.active { color:var(--ink); background:#2d323b; border-color:var(--accent); }
  .rt-wrap { border:1px solid var(--line); border-radius:0 6px 6px 6px; padding:8px;
             background:var(--panel); }
  .rt-tools { display:flex; flex-wrap:wrap; gap:4px; align-items:center;
              margin-bottom:7px; }
  .rt-tools button { padding:3px 9px; font-size:13px; line-height:1; width:auto;
                     min-width:30px; }
  .rt-tools .sep { width:1px; align-self:stretch; background:var(--line); margin:0 3px; }
  .rt-tools input[type=color] { width:30px; height:26px; padding:1px; cursor:pointer; }
  .rt-rich { min-height:96px; overflow:auto; resize:vertical;
             padding:7px 9px; background:var(--bg); color:var(--ink);
             border:1px solid var(--line); border-radius:6px; outline:none; }
  .rt-rich:focus { border-color:var(--accent); }
  .rt-rich ul, .rt-rich ol { margin:0.3em 0; padding-left:1.5em; }
  .rt-rich a { color:var(--accent); }
  .rt-rich code { font-family:monospace; font-size:0.92em; }
  /* A default <pre> does not wrap, and would widen the pane it sits in. */
  .rt-rich pre { white-space:pre-wrap; overflow-x:auto; margin:0.3em 0;
                 font-family:monospace; font-size:0.92em; }
  /* Tables in a note (a loot table, a boss comparison). Without this they get
     the browser's default 3D borders and no padding, which reads as a wall of
     text in a pane this narrow. Header row sticks so a long table stays
     legible while scrolling inside the pane. */
  .rt-rich table { border-collapse:collapse; margin:0.5em 0; width:100%;
                   font-size:0.93em; }
  .rt-rich th, .rt-rich td { border:1px solid var(--line); padding:5px 8px;
                             text-align:left; vertical-align:top; }
  .rt-rich thead th { background:var(--panel); position:sticky; top:0;
                      font-size:0.88em; letter-spacing:0.03em;
                      text-transform:uppercase; color:var(--muted,#9aa7b4); }
  .rt-rich tbody tr:nth-child(even) { background:rgba(127,127,127,0.06); }
  .rt-rich td small { opacity:0.75; }
  .rt-html { min-height:96px; font-family:monospace; font-size:12px; }
  .grid2 { display:grid; grid-template-columns:1fr 1fr; gap:0 14px; }
  button { padding:8px 13px; border:1px solid var(--line); border-radius:6px;
           background:var(--panel); color:var(--ink); cursor:pointer; font:inherit; }
  button:hover { border-color:var(--accent); }
  button.primary { background:var(--accent); color:#10161f; border-color:var(--accent);
                   font-weight:600; }
  button.danger { color:var(--err); }
  .bar { display:flex; gap:8px; flex-wrap:wrap; margin-top:14px; }
  .spacer { flex:1; }
  /* Sticky Save/Delete bar at the top of the idea form — the form is long
     enough that a bottom-anchored Save meant scrolling for every edit. */
  #formbar { position:sticky; top:0; z-index:5; display:flex; gap:8px;
             align-items:center; padding:8px 0 10px; margin:0 0 4px;
             background:var(--bg); border-bottom:1px solid var(--line); }
  #formbar .who { color:var(--mut); font-size:12px; overflow:hidden;
                  white-space:nowrap; text-overflow:ellipsis; }
  /* Pipeline buttons: forward/back one status. A disabled one keeps its label
     (so you can see where the pipeline goes next) and explains itself on hover. */
  #formbar .step { max-width:15em; overflow:hidden; white-space:nowrap;
                   text-overflow:ellipsis; }
  #formbar .step.fwd { border-color:var(--accent); }
  /* Merit is its own control, sitting apart from the pipeline buttons: paying
     the submitter is a decision, never a side effect of a status move. */
  button.award { background:#1e3a2b; color:#9fe8c0; border-color:#2c6b4e;
                 font-weight:600; }
  button[disabled] { opacity:0.42; cursor:not-allowed; }
  button[disabled]:hover { border-color:var(--line); }
  /* Publishing state: hidden ideas are dimmed and chipped everywhere. */
  .chip { display:inline-block; padding:1px 7px; border-radius:10px; font-size:11px;
          border:1px solid var(--line); color:var(--mut); }
  .chip.hidden { background:#42323a; color:#f0c4d2; border-color:#6b4550; }
  .chip.epic { background:#2f3a4a; color:#cfe0ff; border-color:#41556e; }
  .chip.merit { background:#1e3a2b; color:#9fe8c0; border-color:#2c6b4e; }
  /* An idea carrying a manual_step someone RAN and it did not pass. */
  .chip.failed { background:#4a2626; color:#f0b8b8; border-color:#7a3a3a; }
  .chip.missing { background:#4a3a1a; color:#f5d08a; border-color:#7a6128; }
  .chip.threadreq { background:#1f3448; color:#9ecbf0; border-color:#2f5a7a; }
  /* Which realm the idea's code is actually in. Computed server-side from the
     commit: field vs the last promoted sha -- see environment_map(). Colours
     match _REALM_COLORS, which the server monitor already uses for the realms. */
  .chip.env-live      { background:#123a22; color:#7ee2a8; border-color:#2f7a4c; }
  .chip.env-dev       { background:#0f3a3d; color:#8fe3e8; border-color:#2b6f74; }
  .chip.env-rework    { background:#32234a; color:#d2a8ff; border-color:#5a3f7a; }
  .chip.env-reopened  { background:#43350f; color:#f0c96a; border-color:#7a6320; }
  .chip.env-untracked { background:#2f333b; color:#9aa3af; border-color:#454b57; }
  .chip.env-external  { background:#16304f; color:#79c0ff; border-color:#2b5580; }
  .chip.env-missing   { background:#4a2020; color:#ff9d9d; border-color:#8a3535; }
  /* The at-a-glance half: a colour bar down the edge of every row and card. */
  .row[data-env], .card[data-env] { border-left:3px solid transparent; }
  .row[data-env="live"],      .card[data-env="live"]      { border-left-color:#3fb950; }
  .row[data-env="dev"],       .card[data-env="dev"]       { border-left-color:#56d4dd; }
  .row[data-env="rework"],    .card[data-env="rework"]    { border-left-color:#d2a8ff; }
  .row[data-env="reopened"],  .card[data-env="reopened"]  { border-left-color:#d29922; }
  .row[data-env="untracked"], .card[data-env="untracked"] { border-left-color:#555b66; }
  .row[data-env="external"],  .card[data-env="external"]  { border-left-color:#79c0ff; }
  .row[data-env="missing"],   .card[data-env="missing"]   { border-left-color:#ff7b72; }
  .row.hid .t, .card.hid .ct { opacity:0.62; text-decoration:line-through; }
  #rn_out { white-space:pre-wrap; font-family:ui-monospace,Menlo,Consolas,monospace;
            font-size:12px; line-height:1.45; background:var(--bg); color:var(--ink);
            border:1px solid var(--line); border-radius:6px; padding:12px;
            max-height:58vh; overflow:auto; margin:0; }
  .rn-bar { display:flex; gap:8px; align-items:center; margin:8px 0; flex-wrap:wrap; }
  .rn-bar select { max-width:340px; }
  #banner { margin:10px 0; padding:9px 11px; border-radius:6px; display:none;
            white-space:pre-wrap; }
  #banner.ok { display:block; background:#193a2b; color:var(--ok);
               border:1px solid #2c6b4e; }
  #banner.bad { display:block; background:#3a1d1d; color:var(--err);
               border:1px solid #6b2c2c; }
  #banner.warn { display:block; background:#3a3417; color:var(--warn);
               border:1px solid #6b5e2c; }
  .hint { color:var(--warn); font-size:12px; margin-top:3px; min-height:14px; }
  .hint.bad { color:var(--err); }
  .small { color:var(--mut); font-size:12px; }

  /* The dead-link page for `#idea-<id>` with no such id. Deep links get pasted
     into chat and go stale when an item is renamed, so this is a page an admin
     actually sees — it says which id failed and where to look instead. */
  .notfound { max-width:640px; margin:48px auto; padding:20px 24px;
              border:1px solid var(--line); border-radius:8px;
              background:var(--panel, #1b1b1f); }
  .notfound h2 { margin:0 0 10px; font-size:18px; color:var(--err); }
  .notfound p { margin:8px 0; line-height:1.5; }
  .notfound code { background:#00000033; padding:1px 4px; border-radius:3px; }

  /* Admin hand-off panel (design_questions / manual_steps) — internal only. */
  .ho-panel { border:1px solid var(--line); border-radius:6px; padding:10px;
    margin-top:12px; }
  .ho-head { font-weight:600; margin-bottom:8px; }
  .ho-item { border:1px solid var(--line); border-radius:5px; padding:6px;
    margin-bottom:6px; }
  .ho-item.ho-open { border-left:3px solid var(--warn); }
  .ho-item.ho-done { opacity:0.72; }
  .ho-row { display:flex; gap:6px; align-items:flex-start; }
  .ho-row textarea { flex:1; }
  /* Two selects now share the row (status + kind), so neither may stretch. */
  .ho-row select { flex:0 0 auto; width:auto; }
  .ho-row .ho-flag { margin-left:auto; }
  .ho-sr { margin-top:4px; font-size:12px; }
  .ho-del { flex:0 0 auto; line-height:1; padding:4px 8px; }
  .ho-badge { display:inline-block; padding:0 6px; border-radius:999px;
    border:1px solid var(--line); font-size:11px; font-weight:600; }
  .ho-badge.bad { background:#4a2626; color:#f0b8b8; border-color:#7a3a3a; }
  .ho-gate { color:var(--warn); margin-top:6px; }
  /* An unfinished blocker step holds the item back, like an open question. */
  .ho-item.ho-block { border-left:3px solid var(--err); }
  /* Ran and failed: still open, but it needs another code change, not a retry. */
  .ho-item.ho-fail { border-left:3px solid var(--err); }
  .ho-flag { display:flex; align-items:center; gap:4px; font-size:12px;
    color:var(--mut); white-space:nowrap; }
  .ho-flag input { width:auto; margin:0; }
  .ho-item textarea { resize:vertical; }
  /* The tester lane on a UAT step: who holds it, and what they found. */
  .ho-uatbar { display:flex; gap:6px; align-items:center; margin-top:5px;
    flex-wrap:wrap; }
  .ho-uatbar select { flex:0 0 auto; width:auto; font-size:12px; }
  .ho-chip { display:inline-block; padding:1px 7px; border-radius:999px;
    border:1px solid var(--line); font-size:11px; color:var(--mut); }
  .ho-chip.me { border-color:var(--accent); color:var(--fg); }
  .ho-sres { margin-top:4px; font-size:12px; min-height:44px; }
  .ho-ctext { white-space:pre-wrap; font-size:12px; margin-top:3px; }
  .small.bad { color:var(--err); }
  /* A role with no `edit` browses the whole backlog but owns nothing on it, so
     the form reads as a document. Only .tester-ok controls (the three `uat`
     writes) stay live -- select() disables the rest outright, this is just the
     visual half. The server enforces all of it independently. */
  body.readonly #form input, body.readonly #form select,
  body.readonly #form textarea { opacity:0.78; }
  body.readonly #form .rt-tools { display:none; }
  /* Chrome stays CLOAKED until the role is known. `body` ships with this class
     in the markup and applyCapabilities() removes it, so the fail-open frame is
     gone: before this, every role painted the full admin toolbar and lost it
     seconds later when /api/data finally returned with `me`. A tester watching
     Publish to Wiki, Manage groups and LLM Changes appear and vanish is the
     wrong default even though the server refuses every one of those calls.
     Reveal is `style.display=''` -- which CLEARS the inline style rather than
     forcing a value, so it cannot outrank a stylesheet rule that still applies.
     That is why the class must come off BEFORE the inline styles go on. */
  body.caps-unknown [data-cap] { display:none; }
  /* Anonymous viewer: no navigator, no resize handle, and the body grid drops
     to the single workspace column.
     The selectors must be ID-qualified: `#nav { display:flex }` above is an ID
     rule, and `body.public > nav` -- element + class -- LOSES to it on
     specificity, so the navigator stayed on screen. Dropping the grid columns
     is the other half; hiding the element alone would leave its 260px track
     behind as a blank gutter. */
  body.public { grid-template-columns:1fr; grid-template-rows:1fr;
                grid-template-areas:"ws"; }
  body.public #nav, body.public #navdrag { display:none; }
  #publicbar { display:none; }
  body.public #publicbar { display:flex; align-items:baseline; gap:10px;
       flex-wrap:wrap; padding:8px 12px; border-bottom:1px solid var(--line); }
  #publicbar .pb-title { font-weight:600; }
  #publicbar .pb-note, #publicbar .pb-link { font-size:12px; color:var(--mut); }
  #publicbar .spacer { flex:1; }
  #publicbar .pb-link { color:var(--accent); text-decoration:none; }
  #publicbar .pb-link:hover { text-decoration:underline; }
  .pubidea { max-width:70ch; }
  .pubidea h2 { margin:.2em 0 .4em; }
  .pubidea .chips { margin-bottom:6px; }
  .pubnotes { margin:12px 0; line-height:1.5; }
  .pubnotes p:first-child { margin-top:0; }
  .pubnotes img { max-width:100%; }
  .pubthread { margin:18px 0 6px; }
  .pubthread h3 { font-size:14px; margin:0 0 8px; color:var(--mut); }
  .pubmsg { border-left:2px solid var(--line); padding:2px 0 2px 10px;
            margin:0 0 12px; }
  .pubmsg-h { display:flex; gap:8px; align-items:baseline; }
  .pubmsg-h .small { color:var(--mut); }
  /* pre-wrap: a mirrored message is plain text and its line breaks are the
     player's own paragraphing. */
  .pubmsg-b { white-space:pre-wrap; margin-top:2px; }
  .pubmsg-b img { max-width:100%; border-radius:4px; margin-top:6px; }
  .pubshots { display:flex; flex-wrap:wrap; gap:8px; margin-top:8px; }
  .pubshot img { display:block; max-width:100%; max-height:320px;
                 border:1px solid var(--line); border-radius:6px;
                 cursor:zoom-in; }
  .pubshot.broken { display:inline-block; font-size:12px; color:var(--accent); }
  .chk { display:flex; align-items:center; gap:6px; margin-top:8px; font-size:12px;
         color:var(--mut); cursor:pointer; }
  .chk input { width:auto; }
  .linkbtn { background:none; border:none; color:var(--accent); cursor:pointer;
             padding:0; font:inherit; font-size:12px; }
  /* Signed-in identity strip, in the navigator footer. */
  #whobar { padding-top:6px; margin-top:2px; }
  #who { color:var(--mut); font-size:12px; }
  #who::before { content:'●'; color:var(--ok); margin-right:5px; font-size:9px;
                 vertical-align:middle; }
  .modal-bg { position:fixed; inset:0; background:rgba(0,0,0,0.55); display:none;
              align-items:flex-start; justify-content:center; padding:6vh 16px; z-index:9; }
  .modal-bg.show { display:flex; }
  .modal { background:var(--panel); border:1px solid var(--line); border-radius:8px;
           width:min(560px,100%); max-height:86vh; overflow:auto; padding:16px 18px; }
  .modal h2 { margin:0 0 10px; }
  /* Scrolling pick-one list (merit player picker). */
  .picklist { border:1px solid var(--line); border-radius:6px; margin:8px 0;
              max-height:46vh; overflow:auto; }
  .pick-off { opacity:.45; cursor:default; }
  .pick { display:flex; gap:10px; align-items:baseline; padding:6px 9px;
          border-bottom:1px solid var(--line); cursor:pointer; }
  .pick:last-child { border-bottom:none; }
  .pick:hover { background:var(--bg); }
  .mlist { border:1px solid var(--line); border-radius:6px; overflow:hidden; margin:8px 0; }
  .mrow { display:flex; gap:8px; align-items:center; padding:6px 8px;
          border-bottom:1px solid var(--line); }
  .mrow:last-child { border-bottom:none; }
  .mrow input { flex:1; }
  .mrow input.ord { flex:0 0 64px; }
  .mrow .gid { flex:0 0 130px; color:var(--mut); font-size:12px; font-family:monospace;
               white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .mrow .use { flex:0 0 auto; color:var(--mut); font-size:11px; }
  .merit { margin-top:18px; padding:11px 13px; border:1px solid var(--line);
           border-radius:8px; background:#23272f; }
  .merit h3 { margin:0 0 8px; font-size:13px; color:var(--ink); }
  .merit .who { color:var(--accent); }
  .merit .counts { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  .merit .pts { margin-top:9px; font-size:13px; }
  .merit .pts b { font-size:16px; color:var(--ok); }
  .merit .note { color:var(--warn); font-size:11px; margin-top:6px; }
  .merit .sub { color:var(--mut); font-size:11px; margin-top:6px; }
  .merit .bal { color:var(--accent); }
  .merit .muted { color:var(--mut); }
  .txns { width:100%; border-collapse:collapse; margin-top:9px; font-size:12px; }
  .txns th, .txns td { text-align:left; padding:3px 6px; border-bottom:1px solid var(--line); }
  .txns th { color:var(--mut); font-weight:600; }
  .txns td.cost { text-align:right; color:var(--err); font-variant-numeric:tabular-nums; }
  .txns .st { font-size:11px; }
  .txns .st.pending { color:var(--warn); }
  .txns .st.fulfilled { color:var(--ok); }
  .txns .st.cancelled { color:var(--mut); text-decoration:line-through; }
  .txns.audit td { vertical-align:top; }
  .txns.audit td.nw { white-space:nowrap; }
  .txns.audit td.det { word-break:break-word; }
  .txns.audit tr.bad td { color:var(--err); }
  .txns.audit tr.bad td.muted { color:var(--err); opacity:0.75; }
  /* Detail-column chips: one per idea this write actually changed. */
  .txns.audit td.det .idchip { margin:0 6px 2px 0; }
  .txns.audit td.det .idchip.open { text-decoration:underline; }
  .txns.audit td.det .idchip .n { color:var(--mut); font-size:11px; }
  /* The expander row a chip opens, in place under its own audit row -- there
     is only one modal, so a sub-panel would destroy the table behind it. */
  tr.au-diff > td { background:var(--bg2); padding:6px 10px 10px; }
  table.au-fields { width:100%; border-collapse:collapse; font-size:12px; }
  table.au-fields th { text-align:left; color:var(--mut); font-weight:600;
                       padding:2px 6px; }
  table.au-fields td { vertical-align:top; padding:2px 6px;
                       border-bottom:1px solid var(--line); word-break:break-word; }
  table.au-fields td.f { white-space:nowrap; font-family:ui-monospace,monospace; }
  table.au-fields td.v { width:42%; }
  mark.d-del { background:rgba(220,80,80,0.28); color:inherit; }
  mark.d-add { background:rgba(90,190,120,0.28); color:inherit; }
  #mpending.has { color:var(--warn); font-weight:600; }
  /* header external links */
  /* palette finder */
  .pf-bar { display:flex; gap:8px; align-items:center; margin:6px 0; }
  .pf-bar input { flex:1; }
  #pf_results { max-height:52vh; overflow:auto; margin-top:8px; }
  #pf_results table { width:100%; border-collapse:collapse; font-size:12px; }
  #pf_results th, #pf_results td { text-align:left; padding:4px 8px;
    border-bottom:1px solid var(--line); vertical-align:top; }
  #pf_results th { position:sticky; top:0; background:var(--bg2,#161c24);
    color:var(--muted); font-weight:600; }
  #pf_results .pf-path { color:var(--accent); }
  #pf_results .pf-orphan { color:var(--muted); font-style:italic; }
  #pf_results .pf-type { color:var(--muted); text-transform:capitalize; }
  #pf_results .pf-rr { color:var(--muted); font-family:monospace; }
  #pf_results .pf-custom { color:var(--accent); font-weight:600; }
  #pf_results .pf-std { color:var(--muted); }
  .pf-meta { font-size:11px; color:var(--muted); margin-left:auto; }
  /* LLM change review */
  .lc-bar { display:flex; gap:8px; align-items:center; margin:6px 0; flex-wrap:wrap; }
  .lc-group { margin:16px 0 6px; padding:6px 8px; border:1px solid var(--line);
              border-radius:5px; background:var(--bg2,#161c24); }
  .lc-group h3 { margin:0 0 4px; font-size:13px; color:var(--accent); }
  .lc-row { padding:6px 8px; border-bottom:1px solid var(--line); font-size:12px; }
  .lc-row:last-child { border-bottom:none; }
  .lc-file { font-family:monospace; color:var(--muted); }
  .lc-before { color:var(--muted); text-decoration:line-through; }
  .lc-after { color:var(--fg,#dde); }
  .lc-warn { color:#e8a33d; font-size:11px; }
  .lc-risk-hold { border-left:3px solid #d9534f; }
  .lc-risk-review { border-left:3px solid #e8a33d; }
  .lc-risk-auto { border-left:3px solid #4a8f5b; }
  .lc-acts { display:flex; gap:6px; margin-top:4px; }
  .lc-acts button { font-size:11px; padding:2px 8px; }
  .lc-done { opacity:.55; }
  #lc_results { max-height:56vh; overflow:auto; margin-top:8px; }
  /* compare view: one item, its stats, both descriptions */
  .lc-item { margin:14px 0; border:1px solid var(--line); border-radius:5px;
             background:var(--bg2,#161c24); }
  .lc-item > h3 { margin:0; padding:7px 10px; font-size:13px; color:var(--accent);
                  border-bottom:1px solid var(--line); }
  .lc-item h3 .small { color:var(--muted); font-weight:400; }
  .lc-body { display:grid; grid-template-columns:minmax(240px,1fr) 2fr; gap:12px;
             padding:10px; }
  @media (max-width:820px){ .lc-body { grid-template-columns:1fr; } }
  .lc-props { font-size:11px; line-height:1.55; }
  .lc-props li { list-style:none; margin:0 0 2px; }
  .lc-props .rankw { color:var(--accent); }
  .lc-props .rank-top { color:#e8a33d; font-weight:600; }
  .lc-halves { display:flex; flex-direction:column; gap:10px; }
  .lc-half { border-left:3px solid var(--line); padding:2px 0 2px 9px; }
  .lc-half.filled { border-left-color:#4a8f5b; }
  .lc-half .lbl { font-size:10px; text-transform:uppercase; letter-spacing:.06em;
                  color:var(--muted); }
  .lc-half .txt { font-size:12.5px; margin:2px 0 4px; }
  .lc-empty { color:var(--muted); font-style:italic; font-size:12px; }
  .lc-src { font-size:10px; color:var(--muted); }
  .lc-src.sonnet { color:#7aa2f7; }
  .lc-reroll { color:var(--muted); }
  .lc-acts button.rr { border-color:var(--accent); }
  .lc-acts button:disabled { opacity:.5; cursor:progress; }
  .qgroup { margin:14px 0 4px; font-size:13px; color:var(--accent);
            border-bottom:1px solid var(--line); padding-bottom:3px; }
  .qgroup .n { color:var(--mut); font-weight:400; font-size:11px; margin-left:6px; }
  .qrow { display:flex; gap:10px; padding:7px 4px; border-bottom:1px solid var(--line);
          align-items:flex-start; }
  .qrow.done { opacity:0.45; }
  .qrow.failed { border-left:3px solid var(--err); padding-left:6px; }
  .qfail { color:var(--err); font-size:10px; font-weight:700; letter-spacing:.5px; }
  .qrow .qmeta { flex:0 0 210px; }
  .qrow .qtitle { display:block; color:var(--accent); font-size:12px; cursor:pointer;
                  text-align:left; background:none; border:none; padding:0; width:100%; }
  .qrow .qtitle:hover { text-decoration:underline; }
  .qrow .qsub { color:var(--mut); font-size:11px; }
  .qrow .qtext { flex:1; font-size:12px; white-space:pre-wrap; word-break:break-word; }
  .qrow .qctl { flex:0 0 250px; display:flex; gap:5px; flex-wrap:wrap;
                justify-content:flex-end; }
  .qrow .qctl select, .qrow .qctl input { width:auto; font-size:11px; padding:2px 4px; }
  .qrow .qctl input.tester { flex:1 1 110px; min-width:70px; }
  .qblock { color:var(--warn); font-size:10px; font-weight:700; letter-spacing:.5px; }
  /* The tester lane wraps onto its own lines under the step text. */
  .qrow { flex-wrap:wrap; }
  .qrow .qctl.qclaim { flex:1 1 100%; justify-content:flex-start;
                       align-items:center; }
  .qrow .qresult { flex:1 1 100%; color:var(--mut); border-left:2px solid var(--line);
                   padding-left:8px; margin-left:220px; }
  .qrow .qctl button { width:auto; font-size:11px; padding:2px 8px; }
  .qbar { display:flex; gap:8px; align-items:center; margin:6px 0; }
  .qbar input { flex:1; }
  #qresults { max-height:60vh; overflow:auto; }
  /* view toggle */
  /* ---- Navigator ------------------------------------------------------ */
  #navhead { padding:10px 12px 6px; border-bottom:1px solid var(--line); }
  #navmodes { display:flex; gap:4px; margin:6px 0 0; }
  #navmodes button { padding:3px 10px; font-size:12px; width:auto; }
  #navmodes button.on { background:var(--accent); color:#10161f;
                        border-color:var(--accent); font-weight:600; }
  #navq { width:100%; padding:5px 8px; font-size:12px; margin-top:6px; }
  #navbody { flex:1; overflow:auto; padding:6px 0 10px; }
  #navfoot { border-top:1px solid var(--line); padding:8px 12px; }
  .navsec { margin:2px 0 6px; }
  .navsec > h3 { margin:0; padding:6px 12px 3px; font-size:11px; font-weight:600;
                 letter-spacing:0.06em; text-transform:uppercase;
                 color:var(--mut); }
  /* One link per line. This is the whole point of the navigator — the old
     pane wrapped sixteen buttons into a flowing .bar, which is what made it
     unscannable. */
  .navlink { display:block; width:100%; text-align:left; background:none;
             border:none; border-left:2px solid transparent; color:var(--ink);
             padding:5px 12px; font:inherit; font-size:13px; cursor:pointer;
             white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
             text-decoration:none; }
  .navlink:hover { background:#2d323b; border-left-color:var(--line); }
  .navlink.on { background:#33405a; border-left-color:var(--accent); }
  .navlink .n { color:var(--mut); font-size:11px; margin-left:4px; }
  .navlink.has .n { color:var(--warn); font-weight:600; }
  .navlink.ext { color:var(--accent); }
  #navtoggle { width:auto; padding:2px 8px; font-size:12px; line-height:1; }
  /* Collapsed: the same <nav> laid out as a top strip. */
  body.nav-collapsed #nav { border-right:none;
                            border-bottom:1px solid var(--line);
                            flex-direction:row; align-items:center;
                            gap:10px; padding:0 10px; }
  body.nav-collapsed #navhead { border-bottom:none; padding:6px 0;
                                display:flex; align-items:center; gap:8px; }
  body.nav-collapsed #navhead h1, body.nav-collapsed #navmodes,
  body.nav-collapsed #navq, body.nav-collapsed #navfoot .who { display:none; }
  body.nav-collapsed #navbody { flex:1; overflow-x:auto; overflow-y:hidden;
                                padding:0; display:flex; align-items:center;
                                gap:2px; }
  body.nav-collapsed .navsec { display:flex; align-items:center; margin:0; }
  body.nav-collapsed .navsec > h3 { display:none; }
  body.nav-collapsed .navlink { border-left:none; border-bottom:2px solid transparent;
                                padding:6px 9px; }
  body.nav-collapsed .navlink.on { border-bottom-color:var(--accent); }
  body.nav-collapsed #navfoot { border-top:none; padding:0;
                                display:flex; gap:6px; align-items:center; }
  /* History (the navigator's second mode) */
  .histrow { display:block; width:100%; text-align:left; background:none;
             border:none; color:var(--ink); padding:5px 12px; font:inherit;
             font-size:12px; cursor:pointer; }
  .histrow:hover { background:#2d323b; }
  .histrow .ht { display:block; overflow:hidden; text-overflow:ellipsis;
                 white-space:nowrap; }
  .histrow .hm { color:var(--mut); font-size:11px; }

  /* ---- Workspace tabs -------------------------------------------------- */
  #tabbar { display:flex; align-items:stretch; gap:2px; padding:6px 8px 0;
            border-bottom:1px solid var(--line); overflow-x:auto;
            overflow-y:hidden; flex:0 0 auto; scrollbar-width:thin; }
  .wtab { display:flex; align-items:center; gap:6px; flex:0 0 auto;
          max-width:230px; padding:6px 10px; font-size:12px; cursor:pointer;
          color:var(--mut); background:var(--panel);
          border:1px solid var(--line); border-bottom:none;
          border-radius:6px 6px 0 0; margin-bottom:-1px; }
  .wtab:hover { color:var(--ink); }
  .wtab.on { color:var(--ink); background:var(--bg); border-color:var(--accent);
             border-bottom:1px solid var(--bg); }
  .wtab .wt { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .wtab .x { color:var(--mut); font-size:14px; line-height:1; padding:0 2px;
             border-radius:3px; }
  .wtab .x:hover { color:var(--err); background:#3a3f4a; }
  #banner:empty { display:none; }
  #banner { margin:8px 18px 0; position:relative; padding-right:32px; }
  #banner .bnr-x { position:absolute; top:4px; right:6px; background:none;
                   border:none; color:var(--mut); font-size:18px; line-height:1;
                   padding:2px 5px; border-radius:3px; cursor:pointer; }
  #banner .bnr-x:hover { color:var(--err); background:#3a3f4a; }
  #banner .linkbtn { font-size:inherit; }
  #banner .bnr-ign { color:var(--mut); margin-left:8px; }

  /* ---- Filter bar (one per view, both driven by FILTERS) --------------- */
  .filterbar { display:flex; flex-wrap:wrap; gap:6px; align-items:center;
               padding:0 0 10px; margin:0 0 10px;
               border-bottom:1px solid var(--line); }
  .filterbar select { width:auto; padding:4px 6px; font-size:12px; }
  .filterbar .fq { flex:1 1 220px; min-width:160px; width:auto;
                   padding:5px 8px; font-size:12px; }
  .filterbar .chk { margin-top:0; }
  .filterbar .fcount { color:var(--mut); white-space:nowrap; }
  /* ---- Duplicate review (ported in from the old standalone /dupes page) --
     Every rule is scoped under #dupes. The page it came from owned the whole
     document and could style bare `button`, `.chip`, `.head`, `.body`; in here
     those names already belong to the editor, and an unscoped copy would have
     restyled the idea form. */
  #dupes .dbar { display:flex; align-items:center; gap:14px; flex-wrap:wrap;
                 padding:0 0 10px; border-bottom:1px solid var(--line); }
  #dupes .meter { display:flex; align-items:center; gap:8px; color:var(--mut);
                  font-size:12px; }
  #dupes .track { width:150px; height:6px; border-radius:3px;
                  background:var(--line); overflow:hidden; }
  #dupes .fill { height:100%; background:var(--accent); width:0; transition:width .2s; }
  #dupes .dtab { padding:4px 11px; font-size:12px; background:var(--panel);
                 color:var(--mut); border:1px solid var(--line);
                 border-radius:999px; cursor:pointer; width:auto; }
  #dupes .dtab.on { color:var(--ink); border-color:var(--accent); }
  #dupes .dlist { max-width:1080px; display:flex; flex-direction:column;
                  gap:14px; padding:14px 0 0; }
  #dupes .intro { color:var(--mut); font-size:13px; max-width:70ch; }
  #dupes .intro strong { color:var(--ink); font-weight:600; }
  /* One suggestion. The left border is the state stripe: unreviewed is quiet,
     a verdict colours it, so the queue's shape reads without any counting. */
  #dupes .pair { background:var(--panel); border:1px solid var(--line);
                 border-left:3px solid var(--line); border-radius:8px; }
  #dupes .pair.done { border-left-color:var(--ok); }
  #dupes .pair.no   { border-left-color:var(--mut); opacity:.62; }
  #dupes .pair.skip { border-left-color:var(--warn); opacity:.75; }
  #dupes .pair.busy { opacity:.5; pointer-events:none; }
  #dupes .head { display:flex; align-items:center; gap:10px; flex-wrap:wrap;
                 padding:9px 13px; border-bottom:1px solid var(--line); }
  #dupes .pair.collapsed .head { border-bottom:none; }
  #dupes .pair.collapsed .dbody, #dupes .pair.collapsed .why,
  #dupes .pair.collapsed .acts { display:none; }
  #dupes .chip { display:inline-block; font-size:11px; padding:1px 8px;
                 border-radius:999px; border:1px solid var(--line);
                 background:none; color:var(--mut); white-space:nowrap; }
  #dupes .chip.mutual { color:var(--accent); border-color:var(--accent); }
  #dupes .chip.merit  { color:var(--warn); border-color:var(--warn); }
  #dupes .chip.gone   { color:var(--err); border-color:var(--err); }
  #dupes .chip.verdict{ color:var(--ok); border-color:var(--ok); }
  /* Pending approval. Deliberately close to #dupes: the two are read the same
     way, one after the other, and should not feel like different products. */
  #pending .pend{ border:1px solid var(--line); border-radius:8px; padding:10px;
                  margin-bottom:12px; }
  #pending .pend.busy{ opacity:.5; pointer-events:none; }
  #pending .phead{ display:flex; gap:8px; align-items:baseline; }
  #pending .pmeta{ display:flex; gap:10px; align-items:center; margin:4px 0 8px; }
  #pending .pnotes{ border-left:3px solid var(--line); padding-left:10px;
                    margin-bottom:10px; max-height:320px; overflow:auto; }
  #pending .pnotes img{ max-width:100%; max-height:260px; border-radius:6px; }
  #pending .acand{ border:1px solid var(--line); border-radius:6px; padding:8px;
                   margin:6px 0; }
  #pending .acand.echo{ opacity:.72; border-style:dashed; }
  #pending .acmeta{ display:flex; gap:8px; align-items:center; }
  #pending .acmeta .score{ font-variant-numeric:tabular-nums; opacity:.7; }
  #pending .actitle{ margin:2px 0 6px; }
  #pending .pbar{ display:flex; gap:8px; align-items:center; margin-top:8px;
                  flex-wrap:wrap; }
  #pending .plabel{ margin-top:10px; margin-bottom:-4px; }
  #pending .dlink{ font-size:12px; }
  /* Thread links. Same reading rhythm as #pending and #dupes. */
  #links .lrow{ border:1px solid var(--line); border-radius:8px; padding:10px;
                margin-bottom:12px; }
  #links .lrow.busy{ opacity:.5; pointer-events:none; }
  #links .lrow.done{ opacity:.6; }
  #links .lrow.moved{ opacity:.7; border-style:dashed; }
  #links .lhead{ display:flex; gap:8px; align-items:baseline; }
  #links .lmeta{ display:flex; gap:10px; align-items:center; margin:4px 0 8px; }
  #links .lcand{ border:1px solid var(--line); border-radius:6px; padding:8px;
                 margin:6px 0; }
  /* The model agreeing is the strongest signal on the page, so it is the one
     thing given colour. */
  #links .lcand.agrees{ border-color:var(--ok); }
  #links .lcmeta{ display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  #links .lcmeta .score{ font-variant-numeric:tabular-nums; opacity:.7; }
  #links .lctitle{ margin:2px 0 4px; }
  #links .lwhy{ opacity:.8; margin-bottom:6px; }
  #links .lbar{ display:flex; gap:8px; align-items:center; margin-top:8px; }
  #links .dlink{ font-size:12px; }
  /* The link out to a linked forum thread, on the idea form. Deliberately a
     button rather than a bare url: it is the one place the roadmap and the
     forum meet, and it is looked for rather than read past. */
  .discordbar{ display:flex; gap:10px; align-items:center; margin:10px 0; }
  /* Styled to match the editor's own buttons rather than reusing a class:
     it is an <a> because it navigates, and there is no shared .btn here. */
  .discordlink{ padding:8px 13px; border:1px solid var(--line); border-radius:6px;
                background:var(--panel); color:var(--ink); text-decoration:none;
                white-space:nowrap; font:inherit; }
  .discordlink:hover{ border-color:var(--accent); }
  .discordwhy{ color:var(--err); }
  #links .lmanual{ border-top:1px dashed var(--line); margin-top:8px;
                   padding-top:8px; }
  #links .lmanualrow{ display:flex; gap:6px; margin-top:4px; }
  #links .lmanualid{ flex:1; max-width:420px; }


  /* Rehosted Discord screenshots inside an internal comment. Bounded so a
     1600px capture does not push the rest of the panel off screen; click
     opens the full image. */
  .ho-cimg{ max-width:100%; max-height:260px; border-radius:6px;
            border:1px solid var(--line); margin-top:6px; display:block;
            cursor:zoom-in; }
  #dupes .dbody { display:grid; grid-template-columns:1fr 1fr; gap:1px;
                  background:var(--line); }
  #dupes .side { background:var(--panel); padding:12px 13px; display:flex;
                 flex-direction:column; gap:7px; }
  #dupes .side h3 { margin:0; font-size:14px; font-weight:600; line-height:1.3; }
  #dupes .dmeta { display:flex; gap:6px; flex-wrap:wrap; align-items:center; }
  #dupes .just { color:var(--mut); font-size:13px; font-style:italic;
                 border-left:2px solid var(--line); padding-left:9px; }
  #dupes .pick { margin-top:auto; padding:6px 10px; font-size:12px;
                 text-align:left; width:auto; }
  #dupes .pick b { color:var(--accent); font-weight:600; }
  #dupes .why { padding:9px 13px; color:var(--mut); font-size:13px;
                border-top:1px solid var(--line); }
  #dupes .why b { color:var(--ink); font-weight:600; }
  #dupes .acts { display:flex; gap:8px; flex-wrap:wrap; align-items:center;
                 padding:9px 13px; border-top:1px solid var(--line); }
  #dupes .acts button, #dupes .head button { width:auto; padding:5px 12px;
                 font-size:12px; }
  #dupes .msg { font-size:12px; color:var(--mut); }
  #dupes .msg.err { color:var(--err); }
  #dupes .empty { color:var(--mut); padding:26px 0; text-align:center; }
  #dupes .id { font:12px/1.4 ui-monospace,Menlo,Consolas,monospace; color:var(--mut); }
  @media (max-width:720px) { #dupes .dbody { grid-template-columns:1fr; } }
  @media (prefers-reduced-motion:reduce) { #dupes .fill { transition:none; } }
  /* kanban board */
  #board { display:flex; gap:10px; flex:1; min-height:0; align-items:stretch;
           overflow-x:auto; overflow-y:hidden; padding-bottom:6px; }
  .lane { flex:0 0 230px; display:flex; flex-direction:column; min-width:0;
          background:var(--panel); border:1px solid var(--line); border-radius:8px; }
  .lane-h { padding:8px 10px; border-bottom:1px solid var(--line); font-size:12px;
            font-weight:600; display:flex; align-items:center; gap:6px; }
  .lane-h .n { color:var(--mut); font-weight:400; }
  .lane-cards { flex:1; overflow-y:auto; padding:8px; display:flex;
                flex-direction:column; gap:8px; }
  .lane.drop { border-color:var(--accent); }
  .lane.drop .lane-cards { background:#2a3040; }
  .card { background:var(--bg); border:1px solid var(--line); border-radius:6px;
          padding:8px 9px; cursor:pointer; }
  .card:hover { border-color:var(--accent); }
  .card.dragging { opacity:0.45; }
  .card .ct { display:block; font-size:13px; margin-bottom:5px; }
  .card .cmeta { color:var(--mut); font-size:11px; display:block; margin-bottom:6px; }
  .card select { padding:3px 5px; font-size:11px; }
</style>
<!-- Who is signed in, stamped into the page by the / handler. Present so the
     toolbar can be correct at FIRST PAINT rather than after /api/data returns.
     Same shape as the `me` key that response carries (User.public()); nothing
     new is exposed. Substituted server-side -- if that ever fails this stays
     null and the page falls back to the /api/data path, cloaked until then. -->
<script id="me-boot">window.__ME = /*__ME_JSON__*/null;
// Stamped from the Python constant of the same name so the input's
// maxlength and the server's refusal can never disagree.
window.__MAX_TITLE_LEN = /*__MAX_TITLE_LEN__*/100;</script>
</head>
<!-- Both classes are the fail-closed default: nothing gated is visible
     and the form is inert until applyCapabilities() has said otherwise. -->
<body class="caps-unknown readonly">
<!-- The workspace shell: a NAVIGATOR of one-link-per-line, and a main area of
     in-app tabs. Everything here is static markup on purpose — the capability
     gate is the `data-cap` attribute on the element itself (see
     applyCapabilities), so a link cannot be added to the navigator while being
     forgotten in a permissions table. Generating the list from JS would have
     put that gate back into a table.

     ONE roadmap link, and it points at PRODUCTION. There used to be two -
     this realm's and the live one - because Publish reached this realm's
     wiki only and production waited for the next bin/season-promote.sh.
     Publish now pushes the page into the live season's docs/ as well
     (publish_to_live_realm), so the public roadmap IS the roadmap and a
     second link would only ask "which one is real?".
     There is deliberately NO preview of unpublished work here. A /preview
     route serving docs.manual/Roadmap.html raw was tried and removed: that
     file is a page fragment dressed as a document - no wiki chrome, no
     stylesheet at that path, every cross-page link 404 - so it looked
     broken and told you nothing the editor's own board does not. Publish is
     cheap and reversible; use it.
     The two data-brand hrefs are rewritten by bin/season-brand.py, both
     from SEASON_LIVE_WIKI_URL. The wiki link used to be this realm's own
     (SEASON_WIKI_URL, i.e. dev) - it points at production now for the same
     reason the roadmap link always did: the editor is where you check what
     PLAYERS see, and the dev wiki is a build artefact you can read off
     docs/ locally.

     The three external links are the ONLY anchors that keep target="_blank":
     the wiki and the public roadmap are other sites, and the server monitor is
     a separate document meant to sit open on a second screen. Every other link
     in this app is internal and opens a workspace tab (see the delegated click
     handler by routeToKey). -->
<nav id="nav">
  <div id="navhead">
    <div style="display:flex;align-items:center;gap:8px">
      <h1 style="flex:1;margin:0">Roadmap / Merit Backlog</h1>
      <button id="navtoggle" title="Collapse the navigator to a top bar">&#9204;</button>
    </div>
    <div id="navmodes">
      <button id="nav_all" class="on">All</button>
      <button id="nav_hist">History</button>
    </div>
    <input id="navq" placeholder="filter navigator&hellip;">
  </div>
  <div id="navbody">
    <div id="navlinks">
      <div class="navsec"><h3>Views</h3>
        <button class="navlink" data-route="board">Board</button>
        <button class="navlink" data-route="list">List</button>
        <button class="navlink" data-route="dupes" data-cap="edit">Duplicates</button>
        <button class="navlink" data-route="approvals" data-cap="promote_shipped">Pending approval</button>
        <button class="navlink" data-route="thread-links" data-cap="edit">Thread links</button>
      </div>
      <div class="navsec"><h3>Queues</h3>
        <button class="navlink" data-route="queue-toolset" data-cap="edit">Toolset Queue</button>
        <button class="navlink" data-route="queue-uat" data-cap="uat">UAT Queue</button>
        <button class="navlink" data-route="review" data-cap="merit">UAT Review</button>
        <button class="navlink" id="mpending" data-route="pending" data-cap="merit_view">Pending Merit Requests</button>
      </div>
      <div class="navsec"><h3>Release notes</h3>
        <button class="navlink" data-route="notes-testers" data-cap="release_notes">Notes &middot; Testers</button>
        <button class="navlink" data-route="notes-players" data-cap="release_notes">Notes &middot; Players</button>
        <button class="navlink" data-route="notes-admin" data-cap="release_notes_admin">Notes &middot; Admin</button>
      </div>
      <div class="navsec"><h3>Manage</h3>
        <button class="navlink" data-route="groups" data-cap="edit">Groups</button>
        <button class="navlink" data-route="epics" data-cap="edit">Epics</button>
        <button class="navlink" data-route="players" data-cap="merit_view">Players</button>
      </div>
      <div class="navsec"><h3>Tools</h3>
        <button class="navlink" data-route="palette" data-cap="palette">Palette Finder</button>
        <button class="navlink" data-route="changes" data-cap="llm_review">LLM Changes</button>
        <button class="navlink" data-route="audit" data-cap="audit_view">Recent changes</button>
      </div>
      <div class="navsec"><h3>External</h3>
        <a class="navlink ext" data-brand="live-wiki" href="https://homerslotr.com/"
           target="_blank" rel="noopener">Wiki &#8599;</a>
        <a class="navlink ext" data-brand="live-roadmap" href="https://homerslotr.com/manual/Roadmap"
           target="_blank" rel="noopener">Public roadmap &#8599;</a>
        <a class="navlink ext" id="monitorlink" href="/monitor" data-cap="serverlog"
           target="_blank" rel="noopener">Server monitor &#8599;</a>
      </div>
    </div>
    <div id="navhist" hidden></div>
  </div>
  <div id="navfoot">
    <div class="bar" style="margin-top:0">
      <button id="add" data-cap="submit">+ Add idea</button>
      <button id="regen" data-cap="publish">Save &amp; regenerate</button>
      <button id="publish" data-cap="publish">Publish to Wiki &amp; DB</button>
    </div>
    <div class="bar" id="whobar">
      <span id="who" class="small who"></span>
      <span class="spacer"></span>
      <button id="logout" class="linkbtn">Sign out</button>
    </div>
  </div>
</nav>
<div id="navdrag" title="Drag to resize the navigator"></div>
<div id="workspace">
  <!-- Public view only (CSS: body.public). The navigator is hidden for an
       anonymous viewer, and this carries the two things it held that they
       still need: what this site is, and the way in for staff. The Log in
       link keeps the fragment, so /#idea-x -> /login#idea-x -> /#idea-x. -->
  <div id="publicbar">
    <span class="pb-title">Homer&#39;s LotR &mdash; development roadmap</span>
    <span class="pb-note">Read-only. Ideas come from players in Discord.</span>
    <span class="spacer"></span>
    <a class="pb-link" id="pb_login" href="/login">Log in</a>
  </div>
  <div id="tabbar"></div>
  <div id="banner"></div>
  <div id="panes"></div>
</div>
<div class="modal-bg" id="modal"><div class="modal" id="modalbox"></div></div>
<script>
let DATA = {ideas:[], vocab:{groups:[],players:[],statuses:[],ids:[]}, me:{caps:[]}};
// False until /api/data has landed. Deep links are the reason it exists: boot
// opens `#idea-<id>` BEFORE load() resolves, so at that moment every id looks
// missing. Without this flag a pasted link painted "no idea with that id" on a
// perfectly good idea and never corrected itself.
let DATA_READY = false;

// Discord's thread-name cap, stamped from the Python MAX_TITLE_LEN by
// render_page() so the input and the server's refusal cannot drift apart.
const MAX_TITLE_LEN = window.__MAX_TITLE_LEN || 100;

// ---- Access control -------------------------------------------------------
// The server enforces all of this independently; hiding a control here is so
// nobody is invited to press a button that will refuse them. Never treat CAN()
// as the security boundary.
function CAN(cap){ return ((DATA.me && DATA.me.caps) || []).includes(cap); }
// Statuses only `promote_shipped` may set. Kept in step with
// roadmap_publish.SHIPPED_STATUSES / roadmap_auth.SHIPPED_STATUSES.
const SHIPPED_STATUSES = ['manual','implemented','deployed'];
function canSetStatus(st){ return CAN('promote_shipped') || !SHIPPED_STATUSES.includes(st); }
// No `edit` means the document form is a reader, not an editor. A tester still
// writes — but only through the three narrow `uat` endpoints, never /api/save.
function READONLY(){ return !CAN('edit'); }
// The anonymous visitor: no session, served the redacted /api/public-data. It
// is not "a role with fewer buttons" -- the DOCUMENT is different (no
// impl_notes, no manual_steps, no commit, hidden items absent entirely), so
// anything that renders an idea has to know which one it is looking at.
// Written as "has the public cap and NOT the staff one" rather than the cap
// alone: roadmap_auth subtracts view_public from admin and dm precisely so the
// two can never both be true, and this keeps the page correct even if that
// subtraction is ever undone.
function PUBLIC_MODE(){ return !CAN('view') && CAN('view_public'); }
// The in-game player name this session credits UAT work to; '' when the account
// is unbound (the server refuses a claim or a result in that case, and says so).
function ME(){ return ((DATA.me && DATA.me.player_name) || '').trim(); }
function isMine(name){
  const me = ME(); return !!me && (name||'').trim().toLowerCase() === me.toLowerCase();
}

// Every call goes through here so an expired session lands on the login page
// instead of surfacing as a bare "NetworkError" from an unhandled 401.
async function api(url, opts){
  const r = await fetch(url, opts);
  if (r.status === 401){ location.href = '/login'; throw new Error('signed out'); }
  // 403 is a different animal from 401 and used to have no branch at all: the
  // fetch resolved, the caller parsed the error body as data, and the failure
  // was silent. It matters more now that a logged-out viewer is a real caller
  // -- for them a 403 is a bug in this page (it asked for something the public
  // role cannot have), and a silent one is the worst kind.
  if (r.status === 403){
    let msg = 'You do not have access to that.';
    try { const j = await r.clone().json(); if (j && j.message) msg = j.message; }
    catch(e){}
    banner('bad', msg);
  }
  return r;
}
let sel = -1;
let baseVersion = null;      // hash of roadmap.yaml as we last loaded/saved it
let baseHashes = null;   // {id: fingerprint} merge baseline from /api/data
let baseVocab = null;    // same, for the groups/players/epics blocks
// Serialized form state as of the last render — the baseline "unsaved changes"
// is measured against. Comparing a snapshot beats listening for input events:
// the rich-text editors fire plenty of events while initialising, and none of
// those are the user changing anything.
let formSnapshot = null;
// The idea object the open form belongs to. `sel` is only an index, and an
// index silently means a *different* idea the moment DATA.ideas is replaced
// (every load()) or reordered — folding the form back in by index then
// overwrites a neighbour, which reads as "an idea disappeared" plus a
// duplicate-id error. Everything that writes the form back resolves this
// reference instead, and refuses to write at all if it can't find it.
let selRef = null;
function curIdx(){
  if (!selRef) return -1;
  return DATA.ideas.indexOf(selRef);
}
// Is an editable idea form on screen? This replaced the old `view === 'list'`
// test everywhere. Only the ACTIVE tab's pane is attached, so $('#f_id')
// answering means the form belongs to the tab you are looking at.
function inIdeaForm(){
  const t = activeTab();
  return !!(t && t.kind === 'idea' && $('#f_id'));
}
let showCardDropdown = false; // per-card status <select> on board cards (off by default)
// Board lanes, left→right = pipeline flow. Labels come from DATA.vocab.statuses
// (sourced from gen-roadmap.py STATUS) so they never drift.
const BOARD_LANES = ['planned','later','soon','wip','confirmed','design','manual',
                     'implemented','deployed','unlikely'];
// The pipeline the header-bar forward/back buttons walk. `design` and
// `unlikely` sit off it: from either, forward rejoins the chain (design → back
// to work, unlikely → back under consideration) and back is a dead end.
const CHAIN = ['planned','later','soon','wip','confirmed','manual',
               'implemented','deployed'];
const OFFCHAIN_FWD = {design:'confirmed', unlikely:'planned'};
// Labels that read badly as a button. Everything else uses its STATUS label.
const PIPE_LABEL = {deployed:'Deployed to production', implemented:'Ship to test'};
// Statuses from which merit may be paid: once the work is confirmed to be in
// progress, and every stage after it. Merit is NEVER paid by a status move --
// the Award button is the only thing that writes meritdb, and it is deliberately
// independent of where the item sits in the pipeline, so the admin decides both
// WHETHER and WHEN to pay. `design` is included because an item parked there for
// a design question is mid-work too.
const MERIT_STATUSES = ['confirmed','design','manual','implemented','deployed'];
// Sentinel filter value: match rows whose field is empty/unset.
const BLANK = '__BLANK__';
const BLANK_OPT = `<option value="${BLANK}">&lt;Is Blank&gt;</option>`;
const $ = s => document.querySelector(s);

// ---- Filter state ---------------------------------------------------------
// visibleRows() used to read the eight #f_* controls off the DOM on every
// call, which meant the filter bar could exist exactly ONCE in the document.
// Board and List each carry their own bar now, so the state has to live
// somewhere both can read and write: here. One object, two views of it — which
// is what keeps the two bars in sync BY CONSTRUCTION, rather than by copying
// values from one bar to the other and hoping they never diverge.
const FILTERS = {q:'', status:'', type:'', player:'', group:'', epic:'',
                 env:'', hidden:'', discord:'', sort:'status', showDeployed:false,
                 showTriage:false, onlyIncomplete:false};
const FILTER_KEYS = Object.keys(FILTERS);
const FILTERS_LS = 'roadmap.filters';

function loadFilters(){
  try {
    const raw = JSON.parse(localStorage.getItem(FILTERS_LS) || '{}');
    FILTER_KEYS.forEach(k=>{ if (raw[k] !== undefined) FILTERS[k] = raw[k]; });
  } catch(e){ /* private mode, corrupt value: an unfiltered page beats none */ }
}
function saveFilters(){
  try { localStorage.setItem(FILTERS_LS, JSON.stringify(FILTERS)); } catch(e){}
}

// The bar's markup. Every control is addressed by `data-f`, never by id: two
// copies of this are live at once and duplicate ids would make $() ambiguous.
// `showDeployed` is emitted for the list only — the board always shows its
// deployed lane, so the checkbox would be a control that does nothing there.
function filterBarHTML(which){
  return `<div class="filterbar" data-bar="${which}">
    <input class="fq" data-f="q" placeholder="search title, player, group, status…">
    <select data-f="status"></select>
    <select data-f="type"></select>
    <select data-f="player"></select>
    <select data-f="group"></select>
    <select data-f="epic"></select>
    <select data-f="env" data-cap="view"></select>
    <select data-f="hidden" data-cap="view">
      <option value="">Published + hidden</option>
      <option value="pub">Published only</option>
      <option value="hid">Hidden only</option>
    </select>
    <select data-f="discord" data-cap="view">
      <option value="">Any thread state</option>
      <option value="none">No Discord thread</option>
      <option value="has">Has a thread</option>
      <option value="req">Thread requested</option>
      <option value="failed">Thread request refused</option>
      <option value="missing">Thread missing in Discord</option>
    </select>
    <select data-f="sort">
      <option value="status">Sort: status</option>
      <option value="group">Sort: group</option>
      <option value="player">Sort: player</option>
      <option value="date">Sort: date (newest)</option>
      <option value="title">Sort: title</option>
      <option value="file">Sort: file order</option>
    </select>
    ${which==='list' ? `<label class="chk"><input type="checkbox" data-f="showDeployed">
      Show deployed (done)</label>` : ''}
    <!-- Publishing state, triage and data-completeness are questions about the
         RECORD, so they are staff-only: a viewer who cannot change any of them
         has no use for filtering on them, and for the anonymous viewer they are
         meaningless besides (the payload holds no hidden or triaged item to
         filter for). Gated on "view" rather than "edit" so a tester, who
         browses the whole document, keeps them.
         NOTE: no backticks in here -- this comment lives inside a template
         literal, and one would end the string. -->
    <label class="chk" data-cap="view"><input type="checkbox" data-f="showTriage">
      Show in triage</label>
    <label class="chk" data-cap="view"><input type="checkbox" data-f="onlyIncomplete">
      Only missing data</label>
    ${which==='board' ? `<label class="chk" data-cap="edit"><input type="checkbox"
      data-f="cardDropdowns"> Card status dropdowns</label>` : ''}
    <span class="spacer"></span>
    <span class="fcount small"></span>
  </div>`;
}

// Fill the option lists from the loaded vocab. Called per bar on render and
// again after every load(), since the vocab can change under us.
function populateFilterBar(root){
  if (!root) return;
  const q = f => root.querySelector(`[data-f="${f}"]`);
  const sSel=q('status'), tSel=q('type'), pSel=q('player'), gSel=q('group'),
        eSel=q('epic'), vSel=q('env');
  if (eSel) eSel.innerHTML='<option value="">All epics</option>'+BLANK_OPT+
    (DATA.vocab.epics||[]).map(e=>`<option value="${esc(e.id)}">${esc(e.title||e.id)}</option>`).join('');
  if (sSel) sSel.innerHTML='<option value="">All statuses</option>'+
    DATA.vocab.statuses.map(s=>`<option value="${esc(s.id)}">${esc(s.id)} — ${esc(s.label)}</option>`).join('');
  if (tSel) tSel.innerHTML='<option value="">All types</option>'+
    (DATA.vocab.types||[]).map(t=>`<option value="${esc(t.id)}">${esc(t.label)}</option>`).join('')+
    BLANK_OPT;
  if (pSel) pSel.innerHTML='<option value="">All players</option>'+BLANK_OPT+
    DATA.vocab.players.map(p=>`<option value="${esc(p)}">${esc(p)}</option>`).join('');
  if (gSel) gSel.innerHTML='<option value="">All groups</option>'+
    DATA.vocab.groups.map(g=>`<option value="${esc(g.id)}">${esc(groupTitle(g.id))}</option>`).join('');
  // Environment is server-computed, so its option list comes from the payload
  // rather than from the vocab. This is the triage list: picking "Commit not
  // found" gives exactly the items whose commit: needs fixing.
  if (vSel){
    const states=(DATA.environments&&DATA.environments.states)||[];
    vSel.innerHTML='<option value="">All environments</option>'+
      states.map(x=>`<option value="${esc(x.state)}">${esc(x.label)}</option>`).join('')+
      '<option value="_none">(not built yet)</option>';
  }
  syncFilterBar(root);
}

// Push FILTERS into one bar's controls. Repopulating a <select> drops its
// value, so this always runs after populateFilterBar().
function syncFilterBar(root){
  if (!root) return;
  root.querySelectorAll('[data-f]').forEach(el=>{
    const k = el.dataset.f;
    if (k === 'cardDropdowns'){ el.checked = showCardDropdown; return; }
    if (!(k in FILTERS)) return;
    if (el.type === 'checkbox') el.checked = !!FILTERS[k];
    else el.value = FILTERS[k];
  });
}

function bindFilterBar(root){
  if (!root) return;
  root.querySelectorAll('[data-f]').forEach(el=>{
    const k = el.dataset.f;
    const push = () => {
      if (k === 'cardDropdowns'){ showCardDropdown = el.checked; }
      else FILTERS[k] = (el.type === 'checkbox') ? el.checked : el.value;
      applyFilters();
    };
    if (el.tagName === 'INPUT' && el.type !== 'checkbox') el.oninput = push;
    else el.onchange = push;
  });
}

// One filter changed: persist it, redraw both filter consumers, and bring
// every other live bar back in step with the state that just moved.
function applyFilters(){
  saveFilters();
  renderBoard(); renderList();
  // Every bar, including the ones in DETACHED panes: a tab you are not looking
  // at must already agree with FILTERS by the time you switch to it, or the
  // two views would visibly disagree for one frame.
  allBars().forEach(syncFilterBar);
}

// The filter bars across every open tab, attached or not.
function allBars(){
  const out = [];
  TABS.forEach(t=>{ if (t.pane) out.push(...t.pane.querySelectorAll('.filterbar')); });
  return out;
}

// Both bars carry the "N/M ideas" readout, so it is set on all of them.
function setCount(n){
  // Say what is being left out. A filter that quietly removes rows is how you
  // come to believe a report was never filed -- and these are exactly the rows
  // nobody has looked at yet.
  const triaged = (DATA.ideas||[]).filter(i=>i.triage).length;
  let note = (!FILTERS.showTriage && triaged)
    ? ` · ${triaged} in triage hidden` : '';
  // Shown whether or not the filter is on: the point is to notice, and an
  // idea missing its type is invisible precisely because nothing complains.
  const gaps = (DATA.ideas||[]).filter(i=>missingFields(i).length).length;
  if (gaps && !FILTERS.onlyIncomplete && !PUBLIC_MODE())
    note += ` · ${gaps} missing data`;
  const txt = `${n}/${DATA.ideas.length} ideas${note}`;
  allBars().forEach(b=>{ const c=b.querySelector('.fcount'); if (c) c.textContent=txt; });
}

function statusCls(s){ return s || ''; }
function typeCls(t){ return (t||'').toLowerCase(); }
// Coerce first: not every field arrives as a string. An all-digit commit hash
// (`commit: 45167215955`) comes back from YAML as a *number*, and calling
// .replace on it threw mid-render — the list had already redrawn, so the form
// silently kept showing the previous idea.
function esc(s){ return (s==null?'':String(s)).replace(/[&<>"]/g, c => (
  {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

function groupTitle(id){
  const g = DATA.vocab.groups.find(g=>g.id===id);
  return g ? g.title.replace(/&amp;/g,'&') : (id||'—');
}

async function load(){
  // Two documents, two routes. The public one is a narrower projection built
  // server-side (bin/roadmap_public.py), not this one with fields blanked --
  // see PUBLIC_MODE(). It carries no base_hashes/base_vocab, which is correct:
  // nothing in this mode can save.
  const r = await api(PUBLIC_MODE() ? '/api/public-data' : '/api/data');
  DATA = await r.json();
  DATA_READY = true;
  baseVersion = DATA.version || null;
  // Opaque per-idea fingerprints from the server. We never compute these — we
  // hold them and hand them back on save so the server can tell *which* items
  // we changed and merge around anyone else's edits to other items.
  baseHashes = DATA.base_hashes || null;
  baseVocab = DATA.base_vocab || null;
  applyCapabilities();
  // Vocab can move under us (a group added in another session), so every bar
  // is repopulated — including the ones in detached panes.
  allBars().forEach(b=>populateFilterBar(b));
  renderBoard(); renderList();
  refreshTabTitles();
  // A panel showing pre-reload data is wrong data. Rather than refetch ten
  // panels nobody is looking at, mark them and let activate() redraw the one
  // the admin actually returns to.
  TABS.forEach(t=>{ if (t.kind === 'panel') t.stale = true; });
  // An idea tab that could not resolve its id yet (a deep link opened before
  // this response arrived) is the one idea tab that must be redrawn: it is
  // holding a placeholder, not a form, so there are no unsaved edits to lose.
  TABS.forEach(t=>{ if (t.kind === 'idea' && t.unresolved) t.stale = true; });
  const at = activeTab();
  if (at && (at.kind === 'panel' || (at.kind === 'idea' && at.stale))){ renderTab(at); }
  refreshPending();
}

// Update the "X Pending Merit Requests" button label from the live game DB.
function refreshPending(){
  const btn=$('#mpending'); if(!btn) return;
  // The merit views are gated on `merit_view` -- a `tester` is refused, and
  // firing the request anyway would only file a denied.route row per page load.
  if (!CAN('merit_view')) return;
  api('/api/pending').then(r=>r.json()).then(d=>{
    const n=d.count||0;
    btn.innerHTML = 'Pending Merit Requests'
      + (n ? ` <span class="n">${n}</span>` : '');
    btn.classList.toggle('has', n>0);
  }).catch(()=>{});
}

function epicTitle(id){
  const e=(DATA.vocab.epics||[]).find(e=>e.id===id);
  return e ? (e.title||e.id) : (id||'');
}

// Show who is signed in, and take away the chrome this role cannot use. This
// is presentation only: every one of these actions is refused server-side too,
// so a hidden button is a courtesy, never the control.
// `root` scopes the sweep to one freshly rendered pane; with no argument it
// does the whole document (boot, and after every load()).
function applyCapabilities(root){
  const me = DATA.me || {};
  const scoped = !!root;
  root = root || document;
  const who = $('#who');
  if (who && !scoped) who.textContent = me.display_name
    ? `${me.display_name} · ${me.role_label || me.role}` : '';
  // The gate lives on the ELEMENT, as data-cap, not in a table here. One source
  // of truth: adding a gated control is one attribute, and it cannot be added
  // to the markup while being forgotten here. It used to be a list of
  // [id, cap] pairs, and #muatq (UAT Queue) was missing from it -- so it was
  // shown to every role by accident rather than by decision.
  //
  // The class comes off FIRST. Reveal writes style.display='' (clearing the
  // inline style), which loses to `body.caps-unknown [data-cap]{display:none}`
  // while that rule still applies.
  document.body.classList.remove('caps-unknown');
  root.querySelectorAll('[data-cap]').forEach(el=>{
    el.style.display = CAN(el.dataset.cap) ? '' : 'none';
  });
  if (scoped) return;
  // A box whose every control was just hidden is empty margins -- a navigator
  // section with no links a `tester` may use, or the first action bar, which
  // holds none of the three caps a tester has.
  document.querySelectorAll('#navfoot .bar, .navsec').forEach(box=>{
    const kids = [...box.children].filter(el=>el.tagName!=='H3');
    const live = kids.some(el=>el.style.display !== 'none');
    box.style.display = live ? '' : 'none';
  });
  // A role with no `edit` (today: `tester`) browses the whole backlog but owns
  // nothing on it. The class drives the CSS that greys the form out; every
  // individual control ALSO checks CAN() before it fires, and the server
  // enforces all of it independently — this is a courtesy, not the control.
  document.body.classList.toggle('readonly', READONLY());
  if (READONLY()) showCardDropdown = false;
  // The anonymous viewer gets the workspace with no navigator at all: every
  // link in it is gated on a capability they do not hold, so what survives the
  // sweep above is one heading and two views they already have as fixed tabs.
  // Hiding the whole column is not a second gate -- it is the same gate,
  // rendered honestly.
  document.body.classList.toggle('public', PUBLIC_MODE());
}

// ---- Workspace tabs -------------------------------------------------------
// ServiceNow's workspace, in about 150 lines: the navigator holds links, and a
// link opens a TAB in the main area rather than replacing what is there.
//
// THE ONE DESIGN DECISION EVERYTHING ELSE FOLLOWS FROM: a tab's pane is a real
// DOM node, but only the ACTIVE one is attached to #panes. The rest sit
// detached, held by the tab record.
//
// That is what makes tabs safe to bolt onto this page at all. Every renderer
// here addresses its widgets by global id through $() — #form, #f_title,
// #board, #q_close — and two panels alive in the document at once would make
// every one of those ambiguous. A detached node is invisible to
// document.querySelector, so $('#f_title') can only ever match the tab you are
// looking at, which is also the only tab you can type into or save.
//
// Detaching keeps input values and bound handlers, so switching tabs costs no
// re-render and, crucially, does not throw away unsaved edits in an idea form.
// The one thing it does lose is scroll position, which activate() saves and
// restores by hand — see captureScroll/restoreScroll below.
const TABS = [];         // [{key, kind, ref, title, fixed, pane, scroll, stale}]
let activeKey = null;

// ---- Scroll memory --------------------------------------------------------
// Where you were in a tab is part of that tab, and it survives a reload: coming
// back to a long list or a wide board and being thrown to the top-left is the
// single most-repeated annoyance in this app.
//
// #panes is not the only scroller. The board scrolls HORIZONTALLY (#board,
// overflow-x) with each lane scrolling vertically inside it (.lane-cards), and
// the list has its own #list box. So rather than name them, find every element
// in the pane that is actually scrolled and remember it by id — falling back to
// its position among the pane's scrollers for the ones with no id. Anything
// that has moved since is simply not restored; nothing here can throw.
const TABS_LS = 'roadmap.tabs';
let TABS_BOOTING = true;   // don't persist the tab set while building it
// The last session's saved state, read once at boot. openTab() consumes a
// tab's offsets out of `.scroll` and deletes them, so reopening a tab you
// closed in THIS session starts at the top, the way opening it fresh should.
let SAVED_TABS = {};

function scrollers(pane){
  const out = [];
  if (!pane) return out;
  const all = [pane].concat(Array.prototype.slice.call(pane.querySelectorAll('*')));
  all.forEach(el=>{
    if (el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1)
      out.push(el);
  });
  return out;
}

function captureScroll(t){
  if (!t) return;
  try {
    const panes = $('#panes');
    const s = {top: panes ? panes.scrollTop : 0,
               left: panes ? panes.scrollLeft : 0, inner: {}};
    scrollers(t.pane).forEach((el, i)=>{
      if (!el.scrollTop && !el.scrollLeft) return;
      s.inner[el.id || ('@' + i)] = [el.scrollTop, el.scrollLeft];
    });
    t.scroll = s;
  } catch(e){ /* a scroll position is never worth an exception */ }
}

function applyScroll(t){
  const s = t && t.scroll; if (!s) return;
  try {
    const panes = $('#panes');
    if (panes){ panes.scrollTop = s.top || 0; panes.scrollLeft = s.left || 0; }
    const els = scrollers(t.pane);
    els.forEach((el, i)=>{
      const v = s.inner[el.id || ('@' + i)];
      if (v){ el.scrollTop = v[0]; el.scrollLeft = v[1]; }
    });
  } catch(e){}
}

// A pane that has not painted yet has nothing to scroll, and a panel fills
// itself from a fetch, so one assignment lands on an empty box and does
// nothing. Re-apply on the next frame and once more shortly after — but only
// while this is still the front tab and nothing has scrolled in the meantime,
// so a late retry can never yank the admin back from somewhere they just went.
function restoreScroll(t){
  if (!t || !t.scroll) { const p0 = $('#panes');
                         if (p0){ p0.scrollTop = 0; p0.scrollLeft = 0; } return; }
  applyScroll(t);
  const again = ()=>{
    if (activeKey !== t.key) return;
    const panes = $('#panes');
    if (panes && (panes.scrollTop || panes.scrollLeft)) return;
    applyScroll(t);
  };
  requestAnimationFrame(again);
  setTimeout(again, 300);
}

function saveTabs(){
  if (TABS_BOOTING) return;
  try {
    const scroll = {};
    TABS.slice(0, 30).forEach(t=>{ if (t.scroll) scroll[t.key] = t.scroll; });
    localStorage.setItem(TABS_LS, JSON.stringify({
      active: activeKey,
      order: TABS.slice(0, 30).filter(t=>!t.fixed).map(t=>t.key),
      scroll: scroll}));
  } catch(e){ /* private mode, quota: the tabs just don't persist */ }
}
function loadTabs(){
  try { return JSON.parse(localStorage.getItem(TABS_LS) || '{}') || {}; }
  catch(e){ return {}; }
}

// scroll does not bubble, but a capturing listener on the document still sees
// every one of them — which is how the lanes and #list are covered without
// wiring a handler per pane.
let scrollSaveTimer = null;
document.addEventListener('scroll', ()=>{
  const t = activeTab(); if (!t) return;
  clearTimeout(scrollSaveTimer);
  scrollSaveTimer = setTimeout(()=>{ captureScroll(t); saveTabs(); }, 150);
}, true);

// Panel tabs (everything that used to be a modal) write through panelHTML(),
// which needs to know where to put its markup. Null means "no panel tab is
// active", and panelHTML() then falls back to the real modal — which is what
// keeps guard() and the confirm dialogs genuinely modal.
let RENDER_TARGET = null;

// route -> tab definition. `fixed` tabs are created at boot and cannot be
// closed. The render function is the panel opener that used to be wired to a
// left-pane button; it writes through panelHTML() and so lands in the pane.
const TAB_DEFS = {
  board:  {title:'Board', kind:'board', fixed:true, render:renderBoardPane},
  list:   {title:'List',  kind:'list',  fixed:true, render:renderListPane},
  dupes:  {title:'Duplicates',          render:()=>openDupes()},
  approvals: {title:'Pending approval', render:()=>openApprovals()},
  'thread-links': {title:'Thread links', render:()=>openLinks()},
  'queue-toolset': {title:'Toolset Queue', render:()=>openQueue('toolset')},
  'queue-uat':     {title:'UAT Queue',     render:()=>openQueue('uat')},
  review:  {title:'UAT Review',          render:()=>openReview()},
  pending: {title:'Pending Merit',       render:()=>openPending()},
  'notes-testers': {title:'Notes · Testers', render:()=>openReleaseNotes('testers')},
  'notes-players': {title:'Notes · Players', render:()=>openReleaseNotes('players')},
  'notes-admin':   {title:'Notes · Admin',   render:()=>openReleaseNotes('admin')},
  groups:  {title:'Groups',        render:()=>openGroups()},
  epics:   {title:'Epics',         render:()=>openEpics()},
  players: {title:'Players',       render:()=>openPlayers()},
  palette: {title:'Palette Finder',render:()=>openPalette()},
  changes: {title:'LLM Changes',   render:()=>openChanges()},
  audit:   {title:'Recent changes',render:()=>openAudit()},
};

function tabFor(key){ return TABS.find(t=>t.key===key) || null; }
function paneFor(key){ const t=tabFor(key); return t ? t.pane : null; }
function activeTab(){ return tabFor(activeKey); }

// `#idea-<id>` is the anchor the /dupes view and every rich-text note already
// emit. Until now NOTHING read it — there was no hashchange listener and no
// location.hash read in the whole page — so clicking one reloaded / and landed
// on the board. This pair is the fix.
function routeToKey(hash){
  const h = String(hash||'').replace(/^[^#]*#/, '').replace(/^#/, '');
  if (!h) return 'board';
  if (h.startsWith('idea-')) return 'idea:' + h.slice(5);
  return TAB_DEFS[h] ? h : 'board';
}
function keyToRoute(key){
  return key.startsWith('idea:') ? '#idea-' + key.slice(5) : '#' + key;
}

function ideaKey(id){ return 'idea:' + id; }
function ideaTitle(id){
  const it = DATA.ideas.find(x=>x.id===id);
  return (it && it.title) ? it.title : (id || 'idea');
}

// Open the tab for `key`, or bring it to the front if it is already open.
// Opening the same thing twice giving one tab (not two) is the whole reason
// keys exist.
function openTab(key){
  const known = tabFor(key);
  if (known){ activate(key); if (known.stale) renderTab(known); return known; }
  const isIdea = key.startsWith('idea:');
  const def = isIdea ? null : TAB_DEFS[key];
  if (!isIdea && !def) return openTab('board');
  // A hand-typed `#notes-admin` should not paint a panel this account may not
  // use. The required capability is read off the navigator link rather than
  // from a table here — same single source of truth applyCapabilities() uses,
  // so a route cannot be added with its gate forgotten. The server refuses the
  // data either way; this is so the refusal is legible instead of an empty box.
  if (!isIdea){
    const cap = routeCap(key);
    if (cap && !CAN(cap)){
      banner('bad', `“${def.title}” needs the ${cap} permission, which this `
        + 'account does not have.');
      return openTab('board');
    }
  }
  const t = {
    key,
    kind: isIdea ? 'idea' : (def.kind || 'panel'),
    ref: isIdea ? key.slice(5) : '',
    title: isIdea ? ideaTitle(key.slice(5)) : def.title,
    fixed: !isIdea && !!def.fixed,
    pane: document.createElement('div'),
    scroll: (SAVED_TABS.scroll || {})[key] || null, stale: false,
    sel: -1, selRef: null, formSnapshot: null, unresolved: false,
  };
  t.pane.className = 'pane';
  if (SAVED_TABS.scroll) delete SAVED_TABS.scroll[key];
  TABS.push(t);
  // Attach BEFORE rendering: the idea form and every panel address their own
  // widgets with $(), which only sees the attached pane.
  activate(key, {skipRender:true});
  renderTab(t);
  restoreScroll(t);        // a tab reopened from the saved set starts where it was
  saveTabs();
  return t;
}

function renderTab(t){
  t.stale = false;
  if (t.kind === 'idea'){
    t.pane.innerHTML = '<div id="form"></div>';
    // `t.obj` is set only for a not-yet-saved idea, which has no id to look up.
    const i = t.obj ? DATA.ideas.indexOf(t.obj)
                    : DATA.ideas.findIndex(x=>x.id===t.ref);
    if (i < 0){
      // Two very different situations, and telling them apart is the whole
      // point: before /api/data lands EVERY id is "missing", so a deep link
      // must wait rather than accuse. load() flips DATA_READY and re-renders.
      t.unresolved = true;
      // For a public viewer the likeliest reason an id is missing is that the
      // item is not published -- the payload never contained it. Saying "no
      // such idea" there would read as a broken link and invite a bug report
      // about a link that is working exactly as intended.
      const gone = PUBLIC_MODE()
        ? `<div class="notfound"><h2>Not public</h2>
             <p>There is no published item with the id
             <code>${esc(t.ref)}</code>. It may not have been announced yet, or
             it may have been renamed or merged into another item.</p>
             <p class="hint">Browse what is published from the
             <a href="#list">List</a> or the <a href="#board">Board</a>.</p>
           </div>`
        : `<div class="notfound"><h2>No such idea</h2>
             <p>Nothing in <code>roadmap.yaml</code> has the id
             <code>${esc(t.ref)}</code>. It may have been renamed, merged into
             another item as a duplicate, or deleted.</p>
             <p class="hint">Check the id in the link — it is the part after
             <code>#idea-</code> — or find the item from the
             <a href="#list">List</a> or the <a href="#board">Board</a>.</p>
           </div>`;
      t.pane.innerHTML = DATA_READY
        ? gone
        : `<p class="hint">Loading <code>${esc(t.ref)}</code>…</p>`;
      return;
    }
    t.unresolved = false;
    select(i);
    return;
  }
  const def = TAB_DEFS[t.key];
  try { def.render(t.pane, t); }
  catch(e){
    console.error('tab render failed', t.key, e);
    t.pane.innerHTML = `<p class="hint">Could not open “${esc(t.title)}”: ${esc(String(e))}</p>`;
  }
}

function activate(key, opts){
  opts = opts || {};
  const t = tabFor(key); if (!t) return;
  const prev = activeTab();
  if (prev && prev !== t){
    // Idea forms lean on five module globals. They are per-TAB state, so they
    // ride with the tab rather than following whichever form rendered last.
    // RT (the notes/impl editors) and HO (the hand-off panel's steps, questions
    // and UAT credits) used to stay behind: switching back to a tab left them
    // pointing at the LAST-rendered tab's widgets, so Save wrote that other
    // idea's notes and UAT steps into this one (gondor-scribe's landed on
    // tournament-maug-doublesword that way).
    if (prev.kind === 'idea'){
      prev.sel = sel; prev.selRef = selRef; prev.formSnapshot = formSnapshot;
      prev.RT = RT; prev.HO = HO;
    }
    captureScroll(prev);
    prev.pane.remove();
  }
  activeKey = key;
  if (t.pane.parentNode !== $('#panes')) $('#panes').appendChild(t.pane);
  if (t.kind === 'idea'){
    sel = t.sel; selRef = t.selRef; formSnapshot = t.formSnapshot;
    // A tab that has never rendered has none yet; its render sets both.
    RT = t.RT || {};
    HO = t.HO || {design_questions: [], manual_steps: [], uat_credits: []};
  } else { selRef = null; formSnapshot = null; }
  // A panel's own controls (Recent changes' "30 days", the queue's refresh)
  // re-render through panelHTML(), so the target has to stay pointed at the
  // visible panel for as long as it is visible.
  RENDER_TARGET = (t.kind === 'panel') ? t.pane : null;
  renderTabBar();
  markNavActive();
  history.replaceState(null, '', keyToRoute(key));
  // Panels re-render every time they come to the front. It costs a refetch,
  // and buys two things: a queue or an audit log is never showing data from
  // whenever you last looked at it, and — the reason it is not optional — the
  // openers bind their own controls with $(), which only sees the ATTACHED
  // pane. A panel rendered while detached would come back with dead buttons.
  // ...and so does an idea tab still holding an unresolved-id placeholder.
  if (!opts.skipRender && (t.kind === 'panel'
      || (t.kind === 'idea' && t.stale))) renderTab(t);
  // After the render, not before: assigning scrollTop to a pane that has not
  // painted its content yet is a no-op.
  if (!opts.skipRender) restoreScroll(t);
  saveTabs();
  recordVisit(t);
}

// Closing always goes through the active tab: isDirty() can only measure the
// form that is attached, so "close a tab you cannot see" would silently
// discard its edits. Activating first makes the guard prompt tell the truth.
function closeTab(key){
  const t = tabFor(key); if (!t || t.fixed) return;
  if (key !== activeKey){ activate(key); }
  guard(()=>{
    const i = TABS.indexOf(t); if (i < 0) return;
    TABS.splice(i, 1);
    t.pane.remove();
    if (activeKey === key){
      activeKey = null;
      const next = TABS[Math.min(i, TABS.length-1)] || TABS[0];
      if (next) activate(next.key);
    } else { renderTabBar(); }
    saveTabs();
  });
}

function renderTabBar(){
  const bar = $('#tabbar'); if (!bar) return;
  bar.innerHTML = TABS.map(t=>`<div class="wtab${t.key===activeKey?' on':''}"
      data-key="${esc(t.key)}" title="${esc(t.title)}">
      <span class="wt">${esc(t.title)}</span>
      ${t.fixed?'':'<span class="x" title="Close">&times;</span>'}
    </div>`).join('');
  bar.querySelectorAll('.wtab').forEach(el=>{
    const key = el.dataset.key;
    el.onclick = e => {
      if (e.target.classList.contains('x')) return closeTab(key);
      activate(key);
    };
    // Middle-click closes, the way a browser tab does.
    el.onauxclick = e => { if (e.button === 1){ e.preventDefault(); closeTab(key); } };
  });
  const on = bar.querySelector('.wtab.on');
  if (on && on.scrollIntoView) on.scrollIntoView({block:'nearest', inline:'nearest'});
}

// Re-title an idea tab after its title is edited, and drop tabs whose idea is
// gone. Called from load() and after a save.
function refreshTabTitles(){
  let changed = false;
  TABS.slice().forEach(t=>{
    if (t.kind !== 'idea') return;
    const it = DATA.ideas.find(x=>x.id===t.ref);
    const title = it ? (it.title || t.ref) : t.title;
    if (title !== t.title){ t.title = title; changed = true; }
  });
  if (changed) renderTabBar();
}

// ---- The two fixed views --------------------------------------------------
function renderBoardPane(pane){
  pane.innerHTML = filterBarHTML('board') + '<div id="board"></div>';
  populateFilterBar(pane); bindFilterBar(pane); applyCapabilities(pane);
  renderBoard();
}
function renderListPane(pane){
  pane.innerHTML = filterBarHTML('list') + '<div id="list"></div>';
  populateFilterBar(pane); bindFilterBar(pane); applyCapabilities(pane);
  renderList();
}

// Open an idea in its own tab. Every route into the editor form goes through
// here: list rows, board cards, `#idea-<id>` anchors, queue "go to" buttons.
function openIdea(id){ if (id) openTab(ideaKey(id)); }

function statusRank(s){
  const i = DATA.vocab.statuses.findIndex(x=>x.id===s);
  return i<0 ? 999 : i;
}

// `which` is the view asking: the board always shows its deployed lane, while
// the list honours the checkbox. Everything else is shared, so both views see
// exactly the same rows in exactly the same order.
function visibleRows(which){
  const q = (FILTERS.q||'').toLowerCase();
  const fs=FILTERS.status, ft=FILTERS.type;
  const fp=FILTERS.player, fg=FILTERS.group;
  const fe=FILTERS.epic;
  // Staff-only filters, ignored in public mode: FILTERS is persisted per
  // browser, so signing out with "Hidden only" set would otherwise leave a
  // public viewer staring at an empty list they have no control to clear.
  const pub = PUBLIC_MODE();
  const fv = pub ? '' : FILTERS.env, fh = pub ? '' : FILTERS.hidden;
  const fd = pub ? '' : FILTERS.discord;
  const showDeployed=(which==='board') || !!FILTERS.showDeployed, sort=FILTERS.sort;
  let rows = DATA.ideas.map((it,idx)=>({it,idx})).filter(({it})=>{
    if (!showDeployed && it.status==='deployed') return false;
    // An idea in triage is a REPORT, not a decision. It carries whatever
    // status it was filed with rather than one anybody chose, so on the board
    // it sits in a lane it was never put in, and in the list it reads as
    // accepted work. The Pending approval tab is where it belongs until it is
    // approved -- this checkbox is for when you want to see it anyway.
    if (!pub && !FILTERS.showTriage && it.triage) return false;
    if (!pub && FILTERS.onlyIncomplete && !missingFields(it).length) return false;
    if (fs && it.status!==fs) return false;
    if (ft){ if (ft===BLANK){ if (it.type) return false; } else if ((it.type||'')!==ft) return false; }
    if (fp){ if (fp===BLANK){ if (it.player) return false; } else if ((it.player||'')!==fp) return false; }
    if (fg && it.group!==fg) return false;
    if (fe){ if (fe===BLANK){ if (it.epic) return false; } else if ((it.epic||'')!==fe) return false; }
    if (fv){
      const st=(envOf(it)||{}).state||'';
      if (fv==='_none'){ if (st) return false; } else if (st!==fv) return false;
    }
    if (fh==='pub' && it.hidden) return false;
    if (fh==='hid' && !it.hidden) return false;
    if (fd && discordState(it)!==fd) return false;
    if (q){
      const hay=[it.title,it.player,it.group,it.status,it.type,it.id,
                 (envOf(it)||{}).label].join(' ').toLowerCase();
      if(!hay.includes(q)) return false;
    }
    return true;
  });
  const cmp = {
    status:(a,b)=> statusRank(a.it.status)-statusRank(b.it.status) || (a.it.title||'').localeCompare(b.it.title||''),
    group: (a,b)=> (groupTitle(a.it.group)).localeCompare(groupTitle(b.it.group)) || statusRank(a.it.status)-statusRank(b.it.status),
    player:(a,b)=> (a.it.player||'~~').toLowerCase().localeCompare((b.it.player||'~~').toLowerCase()) || (a.it.title||'').localeCompare(b.it.title||''),
    date:  (a,b)=> (b.it.date||'').localeCompare(a.it.date||''),
    title: (a,b)=> (a.it.title||'').localeCompare(b.it.title||''),
    file:  (a,b)=> a.idx-b.idx,
  }[sort] || ((a,b)=>a.idx-b.idx);
  rows.sort(cmp);
  return rows;
}

// The fields an idea needs before it can do its job, and what breaks without
// each one. Deliberately NOT "every empty field":
//
//   title, group, status  gen-roadmap.py refuses to build the page without
//                         them -- these are fatal, not untidy.
//   type                  picks the Discord forum an idea's thread opens in
//                         AND its merit value (Defect 1, Enhancement 2,
//                         Exploit 3). Without it the bot silently cannot open
//                         a thread at all, which is how two ideas sat in
//                         `soon` and `wip` with nobody watching them.
//   player                nobody gets the submitter credit, and merit has no
//                         one to pay.
//
// `date` is blank on ~30 ideas ON PURPOSE (a thread the backfill opened is
// not a report date) and `notes` on ~80 more. Flagging those would make this
// filter noise, and a filter that cries wolf is one nobody opens twice.
const REQUIRED_FIELDS = ['title', 'group', 'status', 'type', 'player'];

function missingFields(it){
  return REQUIRED_FIELDS.filter(f => !String(it[f] == null ? '' : it[f]).trim());
}

// Where this idea stands with Discord, in one word. Shared by the filter, the
// chips and the form, so the three can never disagree about what they are
// describing. 'has' beats a stale request; 'missing' beats everything, because
// the bot only writes it about a link that IS there and no longer resolves.
function discordState(it){
  const req = (it.discord_request && typeof it.discord_request==='object')
            ? it.discord_request : {};
  const link = (it.discord && typeof it.discord==='object') ? it.discord : {};
  if (req.state==='missing') return 'missing';
  if (link.url || link.thread_id) return 'has';
  if (req.state==='pending') return 'req';
  if (req.state==='failed') return 'failed';
  return 'none';
}

// Why the bot refused, in its own words where it gave any.
function discordDetail(it){
  const req = (it.discord_request && typeof it.discord_request==='object')
            ? it.discord_request : {};
  return String(req.detail || req.reason || 'no reason recorded');
}

// Publishing-state chips shown on list rows and board cards.
function hasFailedStep(it){
  return (it.manual_steps||[]).some(s=>s && typeof s==='object' && s.status==='failed');
}

function chips(it){
  let out='';
  if (it.hidden) out+='<span class="chip hidden">hidden</span> ';
  if (it.epic) out+=`<span class="chip epic">${esc(epicTitle(it.epic))}</span> `;
  // The rest are the builder's own housekeeping: a failed UAT step, and which
  // required fields an item still lacks. Both are about the RECORD rather than
  // the work, and neither means anything to a player reading the backlog.
  if (PUBLIC_MODE()) return out;
  // Flag only — a failed step never rewrites the idea's status; moving it back
  // to `manual` stays the admin's call.
  if (hasFailedStep(it)) out+='<span class="chip failed">failed</span> ';
  // Naming the field is the whole value: "incomplete" would send you into the
  // form to find out what, which is the work this is meant to save.
  const gaps = missingFields(it);
  if (gaps.length) out+=`<span class="chip missing" title="This idea cannot `
               + `be fully used until these are set">no ${esc(gaps.join(', '))}`
               + `</span> `;
  // Discord state. Deliberately NO chip for 'none': 473 of 604 ideas have no
  // thread, so a chip for it would be on three rows in four and would say
  // nothing. The filter is what answers "which ones have none"; a chip is for
  // the states that want a decision from you.
  const ds = discordState(it);
  if (ds==='req') out+='<span class="chip threadreq" title="Waiting for nwnbot '
               + 'to pick this up; it polls the roadmap every 30 seconds.">'
               + 'thread requested</span> ';
  else if (ds==='failed') out+='<span class="chip failed" title="'
               + esc(discordDetail(it)) + '">thread refused</span> ';
  else if (ds==='missing') out+='<span class="chip failed" title="nwnbot could '
               + 'not find this idea\'s thread in Discord.">thread missing</span> ';
  const env = envOf(it);
  if (env) out+=`<span class="chip env-${env.state}" title="${esc(env.why)}">`
               + `${esc(env.label)}</span> `;
  return out;
}

// Which realm this idea's code is in. Server-computed and read-only: it lives
// in a side map keyed by id, NOT on the idea, because save() posts the ideas
// array back verbatim and anything hung on an idea would reach roadmap.yaml.
function envOf(it){
  const m = (DATA.environments && DATA.environments.by_id) || {};
  return m[it.id] || null;
}

// The list pane is looked up through its TAB, not through $(): applyFilters()
// redraws it while it may be DETACHED (you are on the board), and a detached
// node is invisible to document.querySelector by design.
function renderList(){
  const pane = paneFor('list'); if (!pane) return;
  const box = pane.querySelector('#list'); if (!box) return;
  const rows = visibleRows('list');
  const openIdeas = new Set(TABS.filter(t=>t.kind==='idea').map(t=>t.ref));
  box.innerHTML='';
  rows.forEach(({it,idx})=>{
    const d=document.createElement('div');
    d.className='row'+(openIdeas.has(it.id)?' sel':'')+(it.hidden?' hid':'');
    const env=envOf(it); if (env) d.dataset.env=env.state;
    const tbadge = it.type
      ? `<span class="tbadge ${typeCls(it.type)}">${esc(it.type)}</span> ` : '';
    d.innerHTML=`<span class="t">${esc(it.title||'(untitled)')}</span>
      <span class="meta">${tbadge}<span class="badge ${statusCls(it.status)}">${esc(it.status||'?')}</span>
      ${chips(it)}${esc(groupTitle(it.group))}${it.player?' · '+esc(it.player):''}</span>`;
    // No guard() here any more: opening an idea no longer destroys the form
    // you were in, it opens a second tab beside it.
    d.onclick=()=>openIdea(it.id);
    box.appendChild(d);
  });
  setCount(rows.length);
}

function statusLabel(id){
  const s=(DATA.vocab.statuses||[]).find(x=>x.id===id);
  return s ? s.label : id;
}

let dragIdx = -1;   // idea index currently being dragged across lanes

function renderBoard(){
  const pane = paneFor('board'); if (!pane) return;
  const board = pane.querySelector('#board'); if (!board) return;
  const rows = visibleRows('board');
  const buckets={}; BOARD_LANES.forEach(s=>buckets[s]=[]);
  rows.forEach(({it,idx})=>{ if (buckets[it.status]) buckets[it.status].push({it,idx}); });

  board.innerHTML = BOARD_LANES.map(s=>{
    const cards = buckets[s].map(({it,idx})=>{
      const tbadge = it.type
        ? `<span class="tbadge ${typeCls(it.type)}">${esc(it.type)}</span> ` : '';
      const ddHtml = showCardDropdown
        ? `<select class="cst" data-idx="${idx}" data-cur="${esc(it.status)}">${BOARD_LANES.map(ls=>
            `<option value="${esc(ls)}"${ls===it.status?' selected':''}>${esc(statusLabel(ls))}</option>`).join('')}</select>`
        : '';
      const env=envOf(it);
      // Not draggable without `edit`: a drag ends in /api/save, so for a
      // tester (and now for a logged-out viewer) it could only ever move the
      // card on screen and then be refused by the server.
      return `<div class="card${it.hidden?' hid':''}" draggable="${!READONLY()}" data-idx="${idx}"${
        env?` data-env="${esc(env.state)}"`:''}>
        <span class="ct">${esc(it.title||'(untitled)')}</span>
        <span class="cmeta">${tbadge}${chips(it)}${esc(groupTitle(it.group))}${it.player?' · '+esc(it.player):''}</span>
        ${ddHtml}
      </div>`;
    }).join('');
    return `<div class="lane" data-status="${esc(s)}">
      <div class="lane-h">${esc(statusLabel(s))} <span class="n">${buckets[s].length}</span></div>
      <div class="lane-cards">${cards}</div>
    </div>`;
  }).join('');
  setCount(rows.length);

  // Card click → open that idea in its own workspace tab. The status dropdown
  // must not trigger this.
  board.querySelectorAll('.card').forEach(c=>{
    c.onclick=e=>{ if (e.target.closest('.cst')) return;
      const it=DATA.ideas[+c.dataset.idx]; if (it) openIdea(it.id); };
    c.ondragstart=e=>{ dragIdx=+c.dataset.idx; c.classList.add('dragging');
      e.dataTransfer.effectAllowed='move'; };
    c.ondragend=()=>{ c.classList.remove('dragging'); dragIdx=-1; };
  });
  // Per-card status dropdown fallback.
  board.querySelectorAll('.cst').forEach(sel0=>{
    if (!CAN('promote_shipped'))
      [...sel0.options].forEach(o=>{
        if (!canSetStatus(o.value) && o.value!==sel0.dataset.cur) o.remove(); });
    sel0.onclick=e=>e.stopPropagation();
    sel0.onchange=e=>moveToStatus(+sel0.dataset.idx, e.target.value);
  });
  // Lane drop targets.
  board.querySelectorAll('.lane').forEach(lane=>{
    lane.ondragover=e=>{ e.preventDefault();
      const ok = canSetStatus(lane.dataset.status);
      e.dataTransfer.dropEffect = ok ? 'move' : 'none';
      if (ok) lane.classList.add('drop'); };
    lane.ondragleave=()=>lane.classList.remove('drop');
    lane.ondrop=e=>{ e.preventDefault(); lane.classList.remove('drop');
      if (dragIdx>=0) moveToStatus(dragIdx, lane.dataset.status); };
  });
}

// Change one idea's status (drag drop or dropdown) and persist via Save.
function moveToStatus(idx, status){
  const it=DATA.ideas[idx];
  if (!it || it.status===status) return;
  if (READONLY()) return;   // no `edit`: the save would be refused anyway
  // Refuse here rather than let the save come back 403 — by then the card has
  // already moved on screen and has to be put back.
  if (!canSetStatus(status) || !canSetStatus(it.status)){
    banner('bad', 'Only an administrator can move an item '
      + (canSetStatus(it.status) ? 'to' : 'out of') + ' “'
      + statusLabel(canSetStatus(it.status) ? status : it.status) + '”. '
      + 'Everything up to “In progress” is yours, and this item\'s steps and '
      + 'notes stay editable either way.');
    renderBoard();
    return;
  }
  it.status=status;
  renderBoard();
  commit('/api/save');
}

function opt(value,label,cur){
  return `<option value="${esc(value)}"${value===cur?' selected':''}>${esc(label)}</option>`;
}

// ---- pipeline transitions (header-bar forward/back buttons) --------------
// JS mirror of open_blockers() in the Python half — a blocking manual step that
// isn't done. Legacy bare-string steps were written before the flag existed.
function openBlockers(it){
  return (it.manual_steps||[]).filter(s=>s && typeof s==='object'
    && s.blocker && s.status!=='done');
}
function openQuestions(it){
  return (it.design_questions||[]).filter(q=>q && q.status==='open');
}
function pipeLabel(st){ return PIPE_LABEL[st] || statusLabel(st); }

// What the two pipeline buttons do for this idea. A non-empty `reason` means
// the move isn't legal right now: the button stays visible (so the pipeline is
// still readable) but greyed, with the reason on hover.
function transitions(it){
  const cur = it.status || '';
  const i = CHAIN.indexOf(cur);
  const back = (i > 0) ? CHAIN[i-1] : null;
  const fwd  = (i >= 0) ? (CHAIN[i+1] || null) : (OFFCHAIN_FWD[cur] || null);
  const out = {back:{status:back, label:back?('◀ '+pipeLabel(back)):'', reason:''},
               fwd:{status:fwd, label:fwd?(pipeLabel(fwd)+' ▶'):'', reason:''}};
  if (!back) out.back.reason = (i===0) ? 'Already at the start of the pipeline'
                                       : 'Off the main pipeline — use the Status dropdown';
  if (!fwd)  out.fwd.reason  = (cur==='deployed') ? 'Already the final state'
                                                  : 'No forward step from this status';
  if (!(it.id||'').trim()){
    out.back.reason = out.fwd.reason = 'Give the idea an id and Save it first';
    return out;
  }
  // Shipping gates, same rules the server refuses to save past.
  if (fwd==='implemented' || fwd==='deployed'){
    const n = openBlockers(it).length;
    if (n) out.fwd.reason = n+' unfinished blocker manual step'+(n>1?'s':'');
  }
  if (cur==='design'){
    const n = openQuestions(it).length;
    if (n) out.fwd.reason = n+' open design question'+(n>1?'s':'');
  }
  // Nothing here pays merit. Shipping to test used to be the payment, which meant
  // the button could not be pressed without a `type` and could not be pressed
  // twice; both are now the Award button's problem, and a status move is only
  // ever a status move. `deployed` is normally reached by itself when the code
  // is promoted (bin/roadmap-reconcile-deployed.py); the button is kept so it
  // can be set by hand when a promotion happened out of band.
  if (fwd==='deployed') out.fwd.hint = 'Normally automatic: an item moves here '
    + 'when its commits reach the live season. No merit is paid by this step.';
  // Role gates, last so they override a merely-informational reason. Shown as a
  // disabled button with an explanation rather than a hidden one: "why can't I
  // ship this?" deserves an answer in place. The server enforces the same rules.
  if (fwd && !canSetStatus(fwd))
    out.fwd.reason = 'Only an administrator can move an item to “'
                   + statusLabel(fwd) + '”';
  if (back && !canSetStatus(cur))
    out.back.reason = 'Only an administrator can move an item out of “'
                    + statusLabel(cur) + '”';
  return out;
}

// What the Award/Revoke merit button should do for this idea, or why it can't.
// `show` false means the button isn't offered at all (wrong role, or the item
// hasn't reached a stage where paying makes sense); a non-empty `reason` means
// it is shown greyed with the reason on hover, so "why can't I pay this?" is
// answered in place. The server enforces the same rules.
function meritAction(it){
  const out = {show:false, paid:!!it.merit_awarded, reason:'', pts:0};
  if (!CAN('merit')) return out;
  // Revoke follows the payment, not the pipeline: an item demoted back to `wip`
  // after being paid must still be revokable, or the money is stuck.
  if (!out.paid && !MERIT_STATUSES.includes(it.status || '')) return out;
  out.show = true;
  out.pts = MERIT_POINTS[it.type] || 0;
  if (out.paid) return out;
  const name = (it.player || '').trim();
  if (!(it.id||'').trim())
    out.reason = 'Give the idea an id and Save it first';
  else if (!it.type)
    out.reason = 'Set a type (Defect/Enhancement/Exploit) — it decides how '
               + 'much merit is granted';
  else if (!name || name === 'community')
    out.reason = 'No individual submitter to pay'
               + (name ? ' — this idea is credited to “community”' : '');
  return out;
}

// The idea as the form currently has it, not as the file has it — the pipeline
// buttons must judge the edits you can see (a status just picked, a blocker
// step just ticked done), not the last saved copy.
function liveIdea(){
  const it = DATA.ideas[curIdx()] || {};
  if (!$('#f_id')) return it;
  const ho = HO ? handoffOut() : {};
  return Object.assign({}, it, {
    id: $('#f_id').value.trim(), status: $('#f_status').value,
    type: $('#f_type').value, player: $('#f_player').value.trim(),
    manual_steps: ho.manual_steps || [],
    design_questions: ho.design_questions || []});
}

// The merit button, which is NOT a pipeline button and never moves the status.
// It is its own control precisely so nothing is ever paid as a side effect of
// shipping: the admin presses this when they mean to pay, and can press Revoke
// at any point afterwards.
function meritBtnHTML(ma){
  if (!ma.show) return '';
  if (ma.paid)
    return `<button class="danger" id="revoke"
      title="Take back ${ma.pts} merit point${ma.pts===1?'':'s'} from the submitter"
      >Revoke merit points</button>`;
  return `<button class="award" id="award"${ma.reason?' disabled':''}
    title="${esc(ma.reason || ('Pay '+ma.pts+' merit point'+(ma.pts===1?'':'s')
      + ' into the live merit database'))}"
    >Award merit${ma.pts?(' ('+ma.pts+')'):''}</button>`;
}

function formbarHTML(it){
  const tr = transitions(it);
  const stepBtn = (id, t, cls) => t.status
    ? `<button id="${id}" class="step ${cls}"${t.reason?' disabled':''}
         title="${esc(t.reason || t.hint || ('Move to: '+statusLabel(t.status)))}"
         >${esc(t.label)}</button>`
    : `<button id="${id}" class="step ${cls}" disabled
         title="${esc(t.reason)}">${cls==='fwd'?'▶':'◀'}</button>`;
  return `
      <button class="primary" id="save">Save</button>
      <button class="danger" id="del">Delete</button>
      <span class="spacer"></span>
      ${it.merit_awarded ? '<span class="chip merit">merit paid</span>' : ''}
      ${meritBtnHTML(meritAction(it))}
      ${stepBtn('t_back', tr.back, 'back')}
      ${stepBtn('t_fwd', tr.fwd, 'fwd')}`;
}

// (Re)wire the bar. Called on every render and whenever a field the buttons
// depend on changes, so a status/type/blocker edit re-labels them immediately.
function bindFormbar(){
  const tr = transitions(liveIdea());
  $('#save').onclick = ()=>commit('/api/save');
  $('#del').onclick = del;
  const bb=$('#t_back'), fb=$('#t_fwd'), rb=$('#revoke'), ab=$('#award');
  if (bb && !bb.disabled) bb.onclick = ()=>stepTo(tr.back.status);
  if (fb && !fb.disabled) fb.onclick = ()=>stepTo(tr.fwd.status);
  if (rb) rb.onclick = revokeMerit;
  if (ab && !ab.disabled) ab.onclick = awardFlow;
}

function refreshFormbar(){
  const bar = $('#formbar'); if (!bar) return;
  bar.innerHTML = formbarHTML(liveIdea());
  bindFormbar();
}

// ---- id autofill from the title -----------------------------------------
// An id is a stable key: `dupe_of` points at it, the in-page merge fingerprints
// by it, and `#idea-<id>` anchors are linked from other notes. So this only ever
// FILLS AN EMPTY id — it never rewrites one that already exists, no matter how
// the title later changes.

function slugifyId(title){
  return (title||'')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '')  // "Théoden" -> "Theoden"
    .toLowerCase()
    .replace(/['\u2019]/g, '')            // don't let "boss's" become "boss-s"
    .replace(/[^a-z0-9]+/g, '-')          // everything else becomes a separator
    .replace(/^-+|-+$/g, '');
}

// Trim to a sane length on a word boundary — ids show up in URLs, dupe_of
// pickers and conflict messages, and a 200-char one is unusable there.
function shortenId(slug, max){
  if (slug.length <= max) return slug;
  const cut = slug.slice(0, max);
  const at = cut.lastIndexOf('-');
  return (at > max/2 ? cut.slice(0, at) : cut).replace(/-+$/, '');
}

// Append -2, -3, … until nothing else in the file uses it. `skipIdx` is the row
// being edited, so an id never collides with itself.
function uniqueIdeaId(base, skipIdx){
  // Case-insensitive: the file still carries a few mixed-case ids (e.g.
  // `Commoner-troll-faction`), and minting a lowercase twin of one would give
  // two ids that differ only in case — ambiguous in dupe_of and as an anchor.
  const taken = new Set(DATA.ideas
    .map((x,j)=> j===skipIdx ? null : (x.id||'').toLowerCase())
    .filter(Boolean));
  if (!taken.has(base)) return base;
  for (let n=2; ; n++){
    const cand = base + '-' + n;
    if (!taken.has(cand)) return cand;
  }
}

function autofillIdFromTitle(){
  const idEl = $('#f_id'), titleEl = $('#f_title');
  if (!idEl || !titleEl) return;
  if (idEl.value.trim()) return;          // never overwrite an existing id
  const slug = shortenId(slugifyId(titleEl.value), 60);
  if (!slug) return;                      // title was punctuation only
  idEl.value = uniqueIdeaId(slug, curIdx());
}

// Build the idea form. It writes into #form, which lives in the ACTIVE idea
// tab's pane — and only that pane is attached, so $('#form') is unambiguous
// however many idea tabs are open.
// The public detail tab. NOT the form with its inputs disabled: the public
// payload has no impl_notes, no manual_steps, no commit and no merit, so
// lockFormIfReadOnly() over the ordinary form would render a page of empty
// boxes and invite the reader to wonder what was in them. This renders what a
// player came for -- the note, the credit, and the way into the conversation.
// One mirrored Discord message, split into its parts. nwnbot writes
// `Discord — {author} in {thread} ({url}):\n\n{body}` (sync.COMMENT_TEMPLATE),
// and the server only ever publishes comments that match that header --
// bin/roadmap_public.py's DISCORD_COMMENT_RE. Parsing it here is presentation
// only: a header that does not split just renders whole, never privately.
function splitDiscordComment(text){
  const t = String(text || '');
  const m = t.match(/^Discord\s+[\u2014-]\s([^\n]*?):\n\n([\s\S]*)$/);
  if (!m) return {who:'', url:'', body:t};
  let who = m[1], url = '';
  // Only a discord.com thread link is linkified. The bot composes this header
  // itself from the real thread url, so nothing else should ever appear here --
  // and pinning the host means a header that somehow said otherwise renders as
  // text instead of as a link somebody might trust.
  const w = who.match(/^(.*?)\s+in\s+.*\((https:\/\/discord\.com\/[^)\s]+)\)$/);
  if (w){ who = w[1]; url = w[2]; }
  return {who: who.trim(), url, body: m[2].trim()};
}

// nwnbot appends screenshots to a mirrored message as a trailing block:
//
//   Images:
//   - https://img.homerslotr.com/discord/ab/<hash>.webp
//   - (shot.png — not rehosted; see the thread, the Discord link expires)
//
// (sync.ATTACHMENT_BLOCK / ATTACHMENT_LINE / ATTACHMENT_LOST). Inline, that
// block reads as bot plumbing -- a bare "Images:" heading and a hyphen in front
// of a url. Split it off and the message reads as the player wrote it, with the
// screenshots under it as pictures.
const IMG_BLOCK_RE = /\n+Images:\n((?:-[^\n]*(?:\n|$))+)$/;

function splitImages(body){
  const m = String(body||'').match(IMG_BLOCK_RE);
  if (!m) return {text: body, imgs: [], lost: []};
  const imgs = [], lost = [];
  m[1].split('\n').forEach(line=>{
    // Same host allowlist as commentText(): only a rehosted image is ever put
    // in an <img>. Anything else on a bullet is named rather than dropped, so
    // "this report had a screenshot" survives even when the picture does not.
    const u = line.match(/^-\s+(https:\/\/img\.homerslotr\.com\/[^\s<>"']+?\.(?:webp|png|jpe?g|gif))\s*$/i);
    if (u) imgs.push(u[1]);
    else if (line.trim().startsWith('-')) lost.push(line.replace(/^-\s*/, '').trim());
  });
  return {text: String(body).slice(0, m.index), imgs, lost};
}

// The forum thread, as players wrote it. These are copies of messages that are
// already public in Discord -- the bot mirrors them in, screenshots and all --
// so this is the detail a link to an idea was worth following for. Notes typed
// into the editor never reach here: the server filters on the mirror header,
// not on this renderer.
function publicCommentsHTML(it){
  const cs = it.comments || [];
  if (!cs.length) return '';
  return `<div class="pubthread">
    <h3>From the Discord thread</h3>
    ${cs.map(c=>{
      const d = splitDiscordComment(c.text);
      const who = d.who
        ? (d.url ? `<a href="${esc(d.url)}" target="_blank" rel="noopener noreferrer">${esc(d.who)}</a>`
                 : esc(d.who))
        : 'Discord';
      const im = splitImages(d.body);
      const shots = im.imgs.map(u=>`<a class="pubshot" href="${esc(u)}"
          target="_blank" rel="noopener noreferrer"><img src="${esc(u)}"
          alt="Screenshot from the Discord thread" loading="lazy"></a>`).join('');
      const missing = im.lost.map(x=>`<p class="small">Screenshot: ${esc(x)}</p>`).join('');
      return `<div class="pubmsg">
        <div class="pubmsg-h"><b>${who}</b>
          <span class="small">${esc(c.date||'')}</span></div>
        <div class="pubmsg-b">${commentText(im.text)}</div>
        ${shots ? `<div class="pubshots">${shots}</div>` : ''}${missing}
      </div>`;
    }).join('')}
  </div>`;
}

function renderPublicIdea(it){
  const st = statusLabel(it.status);
  const bits = [];
  if (it.type) bits.push(`<span class="chip ${typeCls(it.type)}">${esc(it.type)}</span>`);
  bits.push(`<span class="chip status ${statusCls(it.status)}">${esc(st)}</span>`);
  if (it.epic) bits.push(`<span class="chip epic">${esc(epicTitle(it.epic))}</span>`);
  bits.push(`<span class="chip">${esc(groupTitle(it.group))}</span>`);
  const credit = it.player
    ? `Requested by <strong>${esc(it.player)}</strong>` : 'Server admin';
  return `<div class="pubidea">
    <h2>${esc(it.title || it.id)}</h2>
    <div class="chips">${bits.join(' ')}</div>
    <p class="small">${credit}${it.date ? ' &middot; ' + esc(it.date) : ''}</p>
    ${it.notes ? `<div class="pubnotes">${it.notes}</div>`
               : '<p class="small">No write-up yet.</p>'}
    ${publicCommentsHTML(it)}
    ${(it.discord && it.discord.url) ? `
    <div class="discordbar">
      <a class="discordlink" href="${esc(it.discord.url)}" target="_blank"
         rel="noopener noreferrer">Open the Discord thread</a>
      <span class="small">The discussion, the screenshots and the reports live
        there.</span>
    </div>` : ''}
  </div>`;
}

// The Discord bar in the idea form. An idea with no thread used to render
// nothing here; now it renders the button that asks for one, and every later
// state of that ask. Wrapped in a stable #dbar by the caller so this can be
// re-rendered on its own -- select() would rebuild the whole form and throw
// away unsaved edits, which is not a fair price for clicking one button.
//
// Hidden and dupe_of items get no button: they can never hold a public thread,
// so offering it would only manufacture a refusal.
function discordBarHTML(it){
  const ds = discordState(it);
  const req = (it.discord_request && typeof it.discord_request==='object')
            ? it.discord_request : {};
  if (ds==='has'){
    return `<div class="discordbar">
      <a class="discordlink" href="${esc((it.discord||{}).url||'')}" target="_blank"
         rel="noopener noreferrer">Open the Discord thread</a>
      <span class="small">This idea is linked to a forum thread; replies there
        reach it, and status changes are posted back.</span>
    </div>`;
  }
  if (!CAN('edit') || it.hidden || it.dupe_of) return '';
  const who = [req.by, req.at].filter(Boolean).join(' on ');
  if (ds==='req'){
    return `<div class="discordbar">
      <button type="button" class="discordlink"
        onclick="discordReq('${esc(it.id)}','cancel')">Cancel request</button>
      <span class="small">Thread requested${who?' by '+esc(who):''}. nwnbot
        polls the roadmap every 30 seconds and opens the thread on its next
        pass &mdash; or says here why it would not.</span>
    </div>`;
  }
  if (ds==='missing'){
    return `<div class="discordbar">
      <button type="button" class="discordlink"
        onclick="discordReq('${esc(it.id)}','recreate')">Re-create thread</button>
      <span class="small discordwhy">nwnbot could not find this idea's thread in
        Discord. Re-creating clears the dead link and asks for a new one.</span>
    </div>`;
  }
  if (ds==='failed'){
    return `<div class="discordbar">
      <button type="button" class="discordlink"
        onclick="discordReq('${esc(it.id)}','request')">Ask again</button>
      <span class="small discordwhy">nwnbot refused: ${esc(discordDetail(it))}</span>
    </div>`;
  }
  return `<div class="discordbar">
    <button type="button" class="discordlink"
      onclick="discordReq('${esc(it.id)}','request')">Request Discord thread</button>
    <span class="small">No forum thread yet. This asks nwnbot for one; it may
      still refuse, and it will say why right here.</span>
  </div>`;
}

// One narrow POST, then patch the in-memory idea and re-render the bar. The
// server hands back the rebased version and fingerprint exactly as the step and
// UAT writes do, so an open form can still Save afterwards without a conflict.
async function discordReq(id, action){
  const it = DATA.ideas.find(x=>x.id===id);
  if (!it) return;
  const bar = $('#dbar');
  if (bar) bar.innerHTML = '<div class="discordbar"><span class="small">Saving&hellip;</span></div>';
  try {
    const r = await api('/api/discord-request',
      {method:'POST', headers:{'Content-Type':'application/json'},
       body: JSON.stringify({id, action})});
    const res = await r.json();
    if (!res.ok){
      banner('bad', res.message || (res.errors||[]).join('\n') || 'Refused.');
      if (res.stale) await load(); else if (bar) bar.innerHTML = discordBarHTML(it);
      return;
    }
    // `recreate` DELETES discord, and Object.assign cannot remove a key, so
    // clear both fields before taking the server's copy of the idea.
    if (res.idea){
      delete it.discord; delete it.discord_request;
      Object.assign(it, res.idea);
    }
    baseVersion = res.version || baseVersion;
    if (res.hashes && baseHashes) Object.assign(baseHashes, res.hashes);
    if (bar) bar.innerHTML = discordBarHTML(it);
    renderList(); renderBoard();
    banner('ok', res.message || 'Done.');
  } catch (e){
    banner('bad', 'Could not reach the editor: ' + e);
    if (bar) bar.innerHTML = discordBarHTML(it);
  }
}

function select(i){
  sel = i; formSnapshot = null; selRef = DATA.ideas[i] || null; renderList();
  const it = DATA.ideas[i];
  const form = $('#form'); if (!form) return;
  if (!it) { form.innerHTML=''; return; }
  if (PUBLIC_MODE()){
    // Nothing below this line is reachable for a public viewer: no snapshot
    // (there is nothing to save), no handoff, no merit lookup, no bindings.
    form.innerHTML = renderPublicIdea(it);
    // An <img> that fails to load renders as NOTHING -- no icon in most
    // browsers, and the anchor around it has no text of its own, so a blocked
    // or missing screenshot left a bare gap under the message and looked like a
    // bug in the page. Fall back to a link that says what it is.
    form.querySelectorAll('.pubshot img').forEach(img=>{
      img.onerror = ()=>{
        const a = img.closest('.pubshot');
        if (!a) return;
        a.classList.add('broken');
        a.textContent = 'Screenshot (opens in a new tab)';
      };
    });
    return;
  }
  // The empty option exists only while the item HAS no group: it is the
  // placeholder a new idea starts on, and offering it on an item that is
  // already filed would just be a way to break one by mis-click.
  const groups = (it.group ? '' : '<option value="">— choose a group —</option>')
      + DATA.vocab.groups.map(g=>opt(g.id, g.title.replace(/&amp;/g,'&'), it.group)).join('');
  // Statuses this account may not set are dropped from the picker -- except
  // the item's OWN current status, which has to stay in the list or selecting a
  // shipped item would silently show (and then save) the wrong status.
  const stats  = DATA.vocab.statuses
      .filter(s=>canSetStatus(s.id) || s.id===it.status)
      .map(s=>opt(s.id, s.id+' — '+s.label, it.status)).join('');
  const types  = ['<option value=""></option>'].concat(
      (DATA.vocab.types||[]).map(t=>opt(t.id, t.label, it.type||''))).join('');
  const players = ['<option value=""></option>'].concat(
      DATA.vocab.players.map(p=>opt(p,p,it.player||''))).join('');
  // A datalist, not a select: ~600 ids is past the point where scrolling a
  // dropdown works, and the browser filters a datalist as you type — on the id
  // AND on the label, so a half-remembered word out of the title finds it.
  // Same shape the Player field already uses.
  const dupeRows = (DATA.vocab.dupes
      || (DATA.vocab.ids||[]).map(id=>({id:id, title:''})))
      .filter(d=>d.id!==it.id);
  const dupes = dupeRows.map(d=>
      `<option value="${esc(d.id)}" label="${esc(d.title||d.id)}"></option>`).join('');
  const epics = ['<option value="">(none)</option>'].concat(
      (DATA.vocab.epics||[]).map(e=>opt(e.id, e.title||e.id, it.epic||''))).join('');
  $('#form').innerHTML = `
    <div id="formbar">${formbarHTML(it)}</div>
    <label>Title (this IS the public one-line description)</label>
    <input id="f_title" maxlength="${MAX_TITLE_LEN}" value="${esc(it.title)}">
    <div class="hint" id="title_count"></div>
    <div class="grid2">
      <div><label>Group</label><select id="f_group">${groups}</select></div>
      <div><label>Status</label><select id="f_status">${stats}</select></div>
    </div>
    <div class="grid2">
      <div><label>Type (Defect / Enhancement / Exploit)</label>
        <select id="f_type">${types}</select></div>
      <div><label>Epic (rolls this item up under one published card)</label>
        <select id="f_epic">${epics}</select></div>
    </div>
    <label class="chk"><input type="checkbox" id="f_hidden"${it.hidden?' checked':''}>
      Hidden &mdash; never publish to the wiki roadmap or the in-game Recent Updates board</label>
    <div class="grid2">
      <div>
        <label>Player (submitter credit)</label>
        <input id="f_player" list="players_dl" value="${esc(it.player||'')}"
               placeholder="(none / admin)">
        <datalist id="players_dl">${players}</datalist>
        <div class="hint" id="player_hint"></div>
      </div>
      <div>
        <label>Duplicate of</label>
        <input id="f_dupe" list="dupes_dl" value="${esc(it.dupe_of||'')}"
               placeholder="(not a duplicate) — type an id or a word from a title">
        <datalist id="dupes_dl">${dupes}</datalist>
        <div class="hint" id="dupe_hint"></div>
      </div>
    </div>
    <div class="grid2">
      <div><label>Date (shown on page)</label>
        <input id="f_date" type="date" value="${esc(it.date||'')}"></div>
      <div><label>Commit (optional git ref)</label>
        <input id="f_commit" value="${esc(it.commit||'')}"></div>
    </div>
    <label>Player docs <span class="small">&mdash; where players read about this:
      a manual page + anchor, e.g. <code>Customizations/Spells.html#soul-fatigue</code>,
      or <code>none</code>. Shown as a &ldquo;How it works&rdquo; link on the public roadmap.</span></label>
    <input id="f_docs" value="${esc(it.docs||'')}"
           placeholder="Customizations/<Topic>.html#<anchor>  or  none">
    <div id="dbar">${discordBarHTML(it)}</div>
    <label>id (stable key; lowercase-hyphen)</label>
    <input id="f_id" value="${esc(it.id||'')}">
    <label>Notes <span class="small">&mdash; player-facing release note, shown on
      the public roadmap. Keep it high level; link to a manual page for detail.</span></label>
    ${rtWidget('notes')}
    <div id="handoff"></div>
    <div class="ho-panel">
      <label>Implementation notes <span class="small">(internal &mdash; never shown
        on the public roadmap). Resrefs, scripts, DB tables, why.</span></label>
      ${rtWidget('impl')}
    </div>
    <p class="small">Order in this list = order in the file. Use the buttons to move.</p>
    <div class="bar">
      <button id="up">↑ Move up</button>
      <button id="down">↓ Move down</button>
    </div>
    <div id="merit"></div>
    <div id="merit_ingame"></div>`;
  bindPlayerHint();
  bindDupeHint();
  bindTitleCount();
  initEditor('notes', it.notes, it.notes_h, NOTES_DEFAULT_H);
  initHandoff(it);
  initEditor('impl', it.impl_notes, it.impl_notes_h, IMPL_DEFAULT_H);
  renderMerit(it.player||'');
  renderMeritIngame(it.player||'');
  $('#f_player').addEventListener('input', e=>{
    const v=e.target.value.trim();
    renderMerit(v); renderMeritIngame(v);
  });
  // Fill the id when the admin tabs/clicks out of an empty-id new idea.
  $('#f_title').addEventListener('blur', autofillIdFromTitle);
  $('#up').onclick = ()=>move(-1);
  $('#down').onclick = ()=>move(1);
  bindFormbar();
  // Status/type/blocker edits change what the pipeline buttons may do. `change`
  // (not `input`) so the rich-text editors don't rebuild the bar per keystroke.
  $('#form').onchange = refreshFormbar;   // property, not addEventListener:
                                          // select() re-renders often and these
                                          // would otherwise stack up.
  // Baseline for the unsaved-changes guard: whatever the form says right now.
  formSnapshot = snapshot();
  lockFormIfReadOnly();
}

// A role with no `edit` (today: `tester`) reads the whole form and writes
// nothing through it. Done here, after every render, rather than by threading a
// flag through the markup: the panel re-renders on its own (renderHandoff) and
// a per-widget `disabled` attribute would have to be repeated in a dozen
// template strings and would be forgotten in the thirteenth.
//
// `.tester-ok` opts a control back in -- those are the three `uat` writes, which
// do not go through /api/save at all. The server refuses everything else on its
// own; this only stops the page inviting a click that would be denied.
function lockFormIfReadOnly(){
  if (!READONLY()) return;
  const f = $('#form'); if (!f) return;
  f.querySelectorAll('input, select, textarea, button').forEach(el=>{
    if (el.closest('.tester-ok') || el.classList.contains('tester-ok')) return;
    el.disabled = true;
  });
  // The rich-text editors are contenteditable, which `disabled` does not reach.
  f.querySelectorAll('[contenteditable]').forEach(el=>
    el.setAttribute('contenteditable', 'false'));
}

// ---- pipeline moves ------------------------------------------------------
// Every move folds the open form in and saves, so an edit made just before
// clicking a pipeline button is never lost. NO status move pays merit — every
// one of them is a plain /api/save. Paying is the Award button (awardFlow →
// /api/award), which leaves the status exactly where it is. The two were one
// control once, which meant shipping to test paid whether you meant to or not,
// and paying a submitter meant shipping the item.
function stepTo(status){
  $('#f_status').value = status;
  return commit('/api/save', false, {stay:true});
}

function doAward(it, cdkey){
  return commit('/api/award', false, {stay:true, extra:{
    idea_id: it.id, cdkey: cdkey||''}});
}

async function awardFlow(){
  const it = liveIdea(); if (!it) return;
  const ma = meritAction(it);
  if (!ma.show || ma.paid) return;
  if (ma.reason) return banner('bad', ma.reason + '.');
  const name = it.player, type = it.type, pts = ma.pts;
  // Resolve the submitter first: an unmatched name gets a picker rather than a
  // failed award (roadmap names and in-game login names drift apart).
  let m = {};
  try { m = await (await api('/api/merit?player='+encodeURIComponent(name))).json(); }
  catch(e){ m = {}; }
  if (m.available && m.matched === false) return pickMeritPlayer(it, name, type, pts);
  const who = m.matched_name || name;
  if (!confirm('Grant '+pts+' merit point'+(pts>1?'s':'')+' ('+type+') to '+who
    + ' in the live merit database?\n\nThis pays the submitter now and does '
    + 'not change the item\'s status.')) return;
  return doAward(it, '');
}

// The roadmap player name matched nothing in meritdb. Show every known player
// and let the admin say who it is; the choice is remembered server-side so the
// same roadmap name resolves by itself next time.
async function pickMeritPlayer(it, name, type, pts){
  let res = {};
  try { res = await (await api('/api/meritplayers')).json(); } catch(e){ res={}; }
  const rows = res.rows || [];
  if (!rows.length){
    banner('bad', 'No merit database players to choose from'
      + (res.reason ? ' — '+res.reason : '') + '.');
    return;
  }
  modalHTML(`<h2>Who is “${esc(name)}”?</h2>
    <p class="small">No merit-database player matched this roadmap name. Pick the
      account to credit with ${pts} point${pts>1?'s':''} (${esc(type)}). The match
      is remembered for next time.</p>
    <input id="mp_q" placeholder="Filter by name…" style="width:100%">
    <div id="mp_list" class="picklist"></div>
    <div class="bar"><span class="spacer"></span><button id="mp_close">Cancel</button></div>`);
  const draw = ()=>{
    const q = ($('#mp_q').value||'').toLowerCase();
    const hits = rows.filter(r=>!q || (r.name||'').toLowerCase().includes(q));
    $('#mp_list').innerHTML = hits.slice(0,200).map((r,i)=>
      `<div class="pick" data-i="${rows.indexOf(r)}"><b>${esc(r.name||'(no name)')}</b>
        <span class="small">balance ${r.balance} · last login ${esc(r.last_login||'—')}</span></div>`
    ).join('') || '<p class="small">No match.</p>';
    $('#mp_list').querySelectorAll('.pick').forEach(d=>{
      d.onclick = ()=>{
        const r = rows[+d.dataset.i];
        if (!confirm('Grant '+pts+' merit point'+(pts>1?'s':'')+' ('+type+') to '
          + r.name + '?\n\n"' + name + '" will be remembered as this account.')) return;
        closeModal();
        doAward(it, r.cdkey);
      };
    });
  };
  $('#mp_q').oninput = draw; draw(); $('#mp_q').focus();
  $('#mp_close').onclick = closeModal;
}

function revokeMerit(){
  const it = DATA.ideas[curIdx()]; if (!it || !it.merit_awarded) return;
  const pts = MERIT_POINTS[it.type] || 0;
  if (!confirm('Take back '+pts+' merit point'+(pts>1?'s':'')+' from '
    + (it.player||'this submitter') + '?\n\nThis subtracts from the live merit '
    + 'database and writes a negative ledger entry. The idea keeps its status; '
    + 'only the "merit paid" flag is cleared.')) return;
  return commit('/api/revoke', false, {stay:true, extra:{idea_id: it.id}});
}

// Lifetime merit for a submitter: count the ideas their merit was really PAID
// for, weighted Defect=1, Enhancement=2, Exploit=3. Keyed on `merit_awarded`
// rather than on a status, because payment now happens at `implemented` and the
// item carries on to `deployed` afterwards — a status test would either miss
// the newly-shipped half or double-count the lifecycle.
const MERIT_POINTS = {Defect:1, Enhancement:2, Exploit:3, UAT:1};
function playerMerit(name){
  const c={Defect:0, Enhancement:0, Exploit:0}; let untyped=0, uat=0;
  const lc=(name||'').toLowerCase();
  DATA.ideas.forEach(it=>{
    // UAT credit is independent of who reported the idea and of its status, so
    // it is counted across EVERY idea, not just this player's paid ones.
    (it.uat_credits||[]).forEach(u=>{
      if(u && u.awarded && (u.player||'').toLowerCase()===lc) uat++;
    });
    if(!it.merit_awarded || (it.player||'')!==name) return;
    if(c[it.type]!=null) c[it.type]++; else untyped++;
  });
  const total=c.Defect*MERIT_POINTS.Defect + c.Enhancement*MERIT_POINTS.Enhancement
            + c.Exploit*MERIT_POINTS.Exploit + uat*MERIT_POINTS.UAT;
  return {c, untyped, uat, total};
}

function renderMerit(name){
  const box=$('#merit'); if(!box) return;
  if(!name){ box.innerHTML=''; return; }
  const {c, untyped, uat, total}=playerMerit(name);
  const awarded=c.Defect+c.Enhancement+c.Exploit;
  const chip=(t,n)=>`<span class="tbadge ${t.toLowerCase()}">${t}: ${n}</span>`;
  const note = untyped>0
    ? `<div class="note">${untyped} paid item(s) for this player have no type set — not counted.</div>` : '';
  box.innerHTML=`<div class="merit">
    <h3>Lifetime merit — <span class="who">${esc(name)}</span></h3>
    <div class="counts">${chip('Defect',c.Defect)} ${chip('Enhancement',c.Enhancement)} ${chip('Exploit',c.Exploit)}
      ${uat?`<span class="tbadge uat">UAT: ${uat}</span>`:''}</div>
    <div class="pts">Total awarded points: <b>${total}</b></div>
    <div class="sub">${awarded} paid idea(s)${uat?` · ${uat} fix${uat>1?'es':''} validated`:''}
      · Defect=1, Enhancement=2, Exploit=3, UAT=1.</div>
    ${note}
  </div>`;
}

// Real in-game merit for a player, read live (read-only) from the game's
// meritdb. Earned is computed from raw counters (Defect=1, Enhancement=2,
// Exploit=3); spend history comes from the redemptions table. Tracks the
// pending fetch so a fast typist doesn't get a stale earlier response.
let meritReq = 0;
function renderMeritIngame(name){
  const box=$('#merit_ingame'); if(!box) return;
  // Same reason as refreshPending(): /api/merit needs `merit_view`.
  if(!name || !CAN('merit_view')){ box.innerHTML=''; return; }
  const my = ++meritReq;
  box.innerHTML=`<div class="merit"><div class="sub">Loading in-game merit…</div></div>`;
  api('/api/merit?player='+encodeURIComponent(name))
    .then(r=>r.json())
    .then(d=>{
      if(my!==meritReq) return;  // a newer request superseded this one
      if(!d.available){
        box.innerHTML=`<div class="merit"><h3>In-game merit</h3>
          <div class="note">${esc(d.reason||'in-game database unavailable')}</div></div>`;
        return;
      }
      if(!d.matched){
        box.innerHTML=`<div class="merit"><h3>In-game merit — <span class="who">${esc(name)}</span></h3>
          <div class="note">No in-game record found for this player name.</div>
          <div class="sub">Name is matched against the account login name in meritdb.</div></div>`;
        return;
      }
      const chip=(t,n)=>`<span class="tbadge ${t.toLowerCase()}">${t}: ${n}</span>`;
      const txns=(d.transactions||[]);
      const rows=txns.map(t=>{
        const when=(t.requested_at||'').slice(0,10);
        const st=(t.status||'').toLowerCase();
        return `<tr>
          <td>${esc(t.reward_label||('#'+(t.reward_id||'?')))}</td>
          <td class="muted">${esc(t.item_tag||'')}</td>
          <td class="cost">${t.cost}</td>
          <td><span class="st ${st}">${esc(t.status||'')}</span></td>
          <td class="muted">${esc(when)}</td>
          <td>${esc(t.note||'')}</td>
        </tr>`;
      }).join('');
      const table = txns.length ? `<table class="txns">
        <tr><th>Reward</th><th>Tag</th><th style="text-align:right">Cost</th><th>Status</th><th>When</th><th>Note</th></tr>
        ${rows}</table>`
        : `<div class="sub">No merit-spending transactions.</div>`;
      box.innerHTML=`<div class="merit">
        <h3>In-game merit — <span class="who">${esc(d.matched_name)}</span></h3>
        <div class="counts">${chip('Defect',d.bugs)} ${chip('Enhancement',d.features)} ${chip('Exploit',d.exploits)}
          ${d.uat?`<span class="tbadge uat">UAT: ${d.uat}</span>`:''}</div>
        <div class="pts">Earned: <b>${d.earned}</b> · Spent: ${d.spent} · Available: <b class="bal">${d.balance}</b></div>
        <div class="sub">Live from meritdb (account-wide). Defect=1, Enhancement=2, Exploit=3.</div>
        ${table}
      </div>`;
    })
    .catch(e=>{
      if(my!==meritReq) return;
      box.innerHTML=`<div class="merit"><h3>In-game merit</h3>
        <div class="note">Could not load in-game merit: ${esc(String(e))}</div></div>`;
    });
}

// ---- rich-text editor widget ---------------------------------------------
// One factory, instantiated per field ('notes' = player-facing release note,
// 'impl' = internal implementation notes). Each instance owns its own tabs,
// toolbar, contenteditable pane and HTML-source textarea, all id-prefixed.
const NOTES_DEFAULT_H = 128;       // px; double the old textarea min-height
const IMPL_DEFAULT_H = 96;
let savedRange = null;             // selection saved before opening the link picker
let RT = {};                       // prefix -> editor instance
let rtActive = null;               // editor a modal (link picker) is inserting into

// Markup for one editor; ids are `<prefix>_tab_rich`, `<prefix>_rich`, etc.
function rtWidget(p){
  return `<div class="tabs">
      <button type="button" class="tab active" id="${p}_tab_rich">Rich text</button>
      <button type="button" class="tab" id="${p}_tab_html">HTML</button>
    </div>
    <div class="rt-wrap">
      <div class="rt-tools" id="${p}_tools">
        <button type="button" data-cmd="bold" title="Bold"><b>B</b></button>
        <button type="button" data-cmd="italic" title="Italic"><i>I</i></button>
        <button type="button" data-cmd="underline" title="Underline"><u>U</u></button>
        <span class="sep"></span>
        <button type="button" data-cmd="insertUnorderedList" title="Bullet list">&bull; List</button>
        <button type="button" data-cmd="insertOrderedList" title="Numbered list">1. List</button>
        <span class="sep"></span>
        <input type="color" id="${p}_color" value="#6ea8fe" title="Font color">
        <span class="sep"></span>
        <button type="button" id="${p}_link" title="Link to another idea">&#128279; Idea</button>
        <button type="button" id="${p}_extlink" title="Insert web link">&#128279; URL</button>
        <button type="button" data-cmd="removeFormat" title="Clear formatting">Clear</button>
      </div>
      <div class="rt-rich" id="${p}_rich" contenteditable="true"></div>
      <textarea class="rt-html" id="${p}_html" style="display:none"></textarea>
    </div>`;
}

// Treat an editor that holds no real text and no block/inline content as empty,
// so blank notes don't serialize a stray "<br>" into roadmap.yaml.
function normalizeNotes(html){
  const tmp=document.createElement('div'); tmp.innerHTML=html||'';
  if (tmp.textContent.trim()==='' && !/<(ul|ol|li|img|a|hr|table)/i.test(html||''))
    return '';
  return (html||'').trim();
}

// Build (or rebuild, after the form re-renders) one editor over `value`.
function initEditor(p, value, savedH, defaultH){
  const rich=$('#'+p+'_rich'), html=$('#'+p+'_html');
  const ed = RT[p] = {
    prefix:p, rich, html, tab:'rich', defaultH,
    visible(){ return this.tab==='html' ? this.html : this.rich; },
    value(){ return normalizeNotes(this.tab==='html'
      ? this.html.value : this.rich.innerHTML); },
    height(){ return Math.round(this.visible().offsetHeight); },
  };
  rich.innerHTML = value || '';
  html.value = value || '';
  const h = (savedH && savedH>0) ? savedH : defaultH;
  rich.style.height = h+'px'; html.style.height = h+'px';
  rich.style.display=''; html.style.display='none';
  $('#'+p+'_tab_rich').classList.add('active');
  $('#'+p+'_tab_html').classList.remove('active');

  $('#'+p+'_tab_rich').onclick=()=>switchNotes(ed,'rich');
  $('#'+p+'_tab_html').onclick=()=>switchNotes(ed,'html');
  $('#'+p+'_tools').querySelectorAll('button[data-cmd]').forEach(b=>{
    b.onmousedown=e=>e.preventDefault();            // keep the editor's selection
    b.onclick=()=>{ rich.focus(); document.execCommand(b.dataset.cmd, false, null); };
  });
  const col=$('#'+p+'_color');
  col.onmousedown=()=>{ saveRange(); };
  col.oninput=()=>{ rich.focus(); restoreRange();
    document.execCommand('foreColor', false, col.value); };
  const lb=$('#'+p+'_link');
  lb.onmousedown=e=>{ e.preventDefault(); saveRange(); };
  lb.onclick=()=>{ rtActive=ed; openIdeaLink(); };
  const xb=$('#'+p+'_extlink');
  xb.onmousedown=e=>{ e.preventDefault(); saveRange(); };
  xb.onclick=()=>{ rtActive=ed; openExtLink(); };

  // Strip pasted chrome (e.g. Discord's whole message DOM) to the same whitelist
  // the Python sanitizer enforces, so it never enters the editor in the first
  // place. Python remains the authoritative backstop on save.
  rich.addEventListener('paste', e=>{
    e.preventDefault();
    const cb=e.clipboardData||window.clipboardData;
    const htmlData=cb && cb.getData('text/html');
    const cleaned = htmlData
      ? cleanPastedHTML(htmlData)
      : esc((cb && cb.getData('text/plain'))||'');
    rich.focus();
    document.execCommand('insertHTML', false, cleaned);
  });
}

// Allowed tags / per-tag attrs — mirrors bin/roadmap_sanitize.py.
const PASTE_TAGS = new Set(['A','B','STRONG','I','EM','U','UL','OL','LI',
  'P','BR','HR','DIV','SPAN','FONT','IMG','BLOCKQUOTE','CODE','PRE']);
const PASTE_ATTRS = {A:['href','target','rel'], FONT:['color'],
  IMG:['src','alt','width','height']};

function cleanPastedHTML(html){
  const tmpl=document.createElement('template');
  tmpl.innerHTML = html||'';
  const walk = node => {
    const out=[];
    node.childNodes.forEach(ch=>{
      if (ch.nodeType===3){ out.push(esc(ch.nodeValue)); return; }   // text
      if (ch.nodeType!==1) return;                                   // skip comments etc.
      const tag=ch.tagName;
      const inner=walk(ch);
      if (!PASTE_TAGS.has(tag)){ out.push(inner); return; }          // unwrap
      const allow=PASTE_ATTRS[tag]||[];
      let attrs='';
      allow.forEach(a=>{
        let v=ch.getAttribute(a); if(v==null) return; v=v.trim();
        if (a==='href' && !(v.startsWith('#')||/^(https?:|mailto:)/i.test(v))) return;
        if (a==='src'  && !/^https?:/i.test(v)) return;
        attrs += ' '+a+'="'+esc(v).replace(/"/g,'&quot;')+'"';
      });
      if (tag==='BR'||tag==='HR'||tag==='IMG') out.push('<'+tag.toLowerCase()+attrs+'>');
      else out.push('<'+tag.toLowerCase()+attrs+'>'+inner+'</'+tag.toLowerCase()+'>');
    });
    return out.join('');
  };
  return walk(tmpl.content);
}

function switchNotes(ed, to){
  const {rich, html, prefix:p} = ed;
  if (to===ed.tab) return;
  const curH = ed.visible().offsetHeight;
  if (to==='html'){ html.value = rich.innerHTML; }
  else { rich.innerHTML = html.value; }
  ed.tab=to;
  rich.style.display = to==='rich'?'':'none';
  html.style.display = to==='html'?'':'none';
  ed.visible().style.height = curH+'px';            // carry the height across views
  $('#'+p+'_tab_rich').classList.toggle('active', to==='rich');
  $('#'+p+'_tab_html').classList.toggle('active', to==='html');
}

function saveRange(){
  const s=window.getSelection();
  savedRange = (s && s.rangeCount) ? s.getRangeAt(0).cloneRange() : null;
}
function restoreRange(){
  if(!savedRange) return;
  const s=window.getSelection(); s.removeAllRanges(); s.addRange(savedRange);
}

function openIdeaLink(){
  const ids = DATA.vocab.ids.filter(id=>id!==(DATA.ideas[curIdx()]||{}).id);
  const rows = ids.map(id=>{
    const t = (DATA.ideas.find(i=>i.id===id)||{}).title || '';
    return `<div class="mrow" style="cursor:pointer" data-id="${esc(id)}">
      <span class="gid" title="${esc(id)}">${esc(id)}</span>
      <span style="flex:1;color:var(--mut);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(t)}</span>
    </div>`;}).join('');
  modalHTML(`<h2>Link to another idea</h2>
    <p class="small">Pick an idea — a link is inserted that jumps to it on the
      published page. Selected text becomes the link label (otherwise the idea title).</p>
    <input id="ilink_f" placeholder="filter ideas…" style="margin-bottom:8px">
    <div class="mlist" id="ilink_rows" style="max-height:48vh;overflow:auto">${rows}</div>
    <div class="bar"><span class="spacer"></span><button id="ilink_close">Cancel</button></div>`);
  const apply=id=>{
    const t=(DATA.ideas.find(i=>i.id===id)||{}).title || id;
    const sel0 = savedRange && savedRange.toString();
    const label = (sel0 && sel0.trim()) ? sel0 : t;
    const link = `<a href="#idea-${id}">${esc(label)}</a>`;
    closeModal();
    insertIntoNotes(link);
  };
  $('#ilink_close').onclick=closeModal;
  const filt=$('#ilink_f');
  filt.oninput=()=>{ const q=filt.value.toLowerCase();
    document.querySelectorAll('#ilink_rows .mrow').forEach(r=>{
      r.style.display = r.textContent.toLowerCase().includes(q)?'':'none'; }); };
  document.querySelectorAll('#ilink_rows .mrow').forEach(r=>
    r.onclick=()=>apply(r.dataset.id));
}

// Insert raw HTML at the saved caret, in the editor whose toolbar opened the
// modal and in whichever of its two tabs is active.
function insertIntoNotes(html){
  const ed = rtActive || RT.notes; if (!ed) return;
  if (ed.tab==='html'){
    const ta=ed.html;
    const a=ta.selectionStart, b=ta.selectionEnd;
    ta.value = ta.value.slice(0,a) + html + ta.value.slice(b);
    ta.focus(); ta.selectionStart=ta.selectionEnd=a+html.length;
  } else {
    ed.rich.focus(); restoreRange();
    document.execCommand('insertHTML', false, html);
  }
}

function openExtLink(){
  const selText = (savedRange && savedRange.toString().trim()) || '';
  modalHTML(`<h2>Insert web link</h2>
    <p class="small">Adds an external link that opens in a new tab. Leave the text
      blank to use the selected text, or the URL itself.</p>
    <label class="small">URL</label>
    <input id="xlink_url" placeholder="https://example.com" style="margin-bottom:8px">
    <label class="small">Link text</label>
    <input id="xlink_txt" placeholder="${esc(selText) || 'link text'}" style="margin-bottom:8px">
    <div class="bar"><span class="spacer"></span>
      <button id="xlink_close">Cancel</button>
      <button id="xlink_ok" class="primary">Insert</button></div>`);
  const apply=()=>{
    let url=$('#xlink_url').value.trim();
    if (!url) return;
    // Normalize so the notes sanitizer (http/https/mailto/# only) accepts it.
    if (!url.startsWith('#') && !/^(https?:|mailto:)/i.test(url)) url='https://'+url;
    const label = $('#xlink_txt').value.trim() || selText || url;
    const link = `<a href="${esc(url).replace(/"/g,'&quot;')}" target="_blank" rel="noopener">${esc(label)}</a>`;
    closeModal();
    insertIntoNotes(link);
  };
  $('#xlink_close').onclick=closeModal;
  $('#xlink_ok').onclick=apply;
  const u=$('#xlink_url');
  u.onkeydown=e=>{ if(e.key==='Enter'){ e.preventDefault(); apply(); } };
  u.focus();
}

function bindPlayerHint(){
  const inp = $('#f_player'); const hint = $('#player_hint');
  const known = new Set(DATA.vocab.players);
  const check = ()=>{
    const v = inp.value.trim();
    hint.textContent = (v && !known.has(v))
      ? `“${v}” is not a known submitter — typo? (saving will still work)` : '';
  };
  inp.oninput = check; check();
}

// Same shape as the player hint, but a typo here is NOT harmless: an unknown
// dupe_of is a validation error that blocks the whole file's save, so say so
// in place rather than let the admin discover it from a whole-file refusal.
function bindDupeHint(){
  const inp = $('#f_dupe'); const hint = $('#dupe_hint');
  if (!inp || !hint) return;
  const rows = DATA.vocab.dupes || [];
  const titles = new Map(rows.map(d=>[d.id, d.title]));
  const check = ()=>{
    const v = inp.value.trim();
    if (!v){ hint.textContent = ''; hint.classList.remove('bad'); return; }
    if (!titles.has(v)){
      hint.textContent = `No idea has the id “${v}” — pick one from the list `
        + `(saving will be refused).`;
      hint.classList.add('bad'); return;
    }
    hint.classList.remove('bad');
    hint.textContent = titles.get(v) || '';
  };
  inp.oninput = check; check();
}

// The title becomes the idea's Discord thread name, so it is capped at
// MAX_TITLE_LEN. The input's own maxlength stops you typing past it; this says
// how much room is left, and turns red on the titles that predate the cap —
// those still save untouched, but any edit has to bring them under it.
function bindTitleCount(){
  const inp = $('#f_title'); const out = $('#title_count');
  if (!inp || !out) return;
  const check = ()=>{
    const n = inp.value.length, left = MAX_TITLE_LEN - n;
    const over = n > MAX_TITLE_LEN;
    out.classList.toggle('bad', over || left <= 10);
    out.textContent = over
      ? `${n}/${MAX_TITLE_LEN} — ${n - MAX_TITLE_LEN} over Discord's `
        + `thread-name limit. It saves as-is, but any edit must bring it under.`
      : (left <= 20 ? `${n}/${MAX_TITLE_LEN} characters` : '');
  };
  inp.addEventListener('input', check); check();
}

// ---- Admin hand-off panel: design_questions + manual_steps -----------------
// These are the admin's to-do surface (the retired admin-action-required.md).
// They are internal: never rendered on the public board, edited only here.
let HO = {design_questions: [], manual_steps: [], uat_credits: []};

// Must match the textarea `min-height` in the CSS above. A smaller value is
// unreachable — min-height wins over the inline height, so the measured
// offsetHeight would never equal it and syncHandoffHeights() would stamp a
// spurious `*_h` on every sub-item of every idea it saved (this is where the
// `step_h: 64` noise all over roadmap.yaml came from).
const HO_DEFAULT_H = 64;
// One ordered list of step states, shared by the hand-off panel and the two
// queue popups so the dropdowns can never drift apart. Mirrors STEP_STATUS.
const STEP_ORDER = ['open','wip','failed','done'];
const STEP_LABEL = {open:'Open', wip:'In progress', failed:'Failed', done:'Complete'};
// The queues speak in tasks rather than workflow states, hence the second map.
const QSTEP_LABEL = {open:'To do', wip:'In progress', failed:'Failed', done:'Done'};
const isFailed = s => s && s.status==='failed';
// The manual_step keys this panel owns and rewrites. Anything else on a step is
// passed through untouched by handoffOut() — see the note there.
const HO_OWNED = ['step','status','kind','blocker','tester','step_h',
                  'claimed_by','result','tested_by','tested_on'];

// A blocker step that isn't Complete holds the item back, exactly as an open
// design question does. Mirrors open_blockers() in the Python half.
function isOpenBlocker(s){ return !!s.blocker && s.status!=='done'; }

function hpx(v){ return ((v && v>0) ? v : HO_DEFAULT_H) + 'px'; }

function initHandoff(it){
  HO = {
    design_questions: (it.design_questions||[]).map(q=>({
      question: q.question||'', status: q.status||'open', answer: q.answer??null,
      question_h: q.question_h||null, answer_h: q.answer_h||null})),
    // Legacy bare-string steps upgrade to the mapping form on load.
    // Every key normalize_step() can emit must survive the round trip: this
    // panel rewrites the whole manual_steps list on save, so a field it fails
    // to carry is a field it DELETES. `kind` and `tester` were dropped here for
    // months, which silently demoted every uat/toolset/publish step to `admin`
    // and dropped it out of both queues and out of open_uat_steps() — the
    // "shipped but not validated" predicate the wiki and the in-game sign share.
    manual_steps: (it.manual_steps||[]).map(s=>
      (typeof s === 'string')
        ? {step:s, status:'open', kind:'admin', blocker:false, tester:'',
           step_h:null}
        : Object.assign({}, s, {
           step:s.step||'', status:s.status||'open',
           kind: STEP_KINDS.indexOf(s.kind)>=0 ? s.kind : 'admin',
           blocker:!!s.blocker, tester:s.tester||'', step_h:s.step_h||null,
           // The tester's half of the step. `tested_by`/`tested_on` are stamped
           // by /api/uat-result and no input owns them, so they are carried
           // through verbatim exactly as uat_credits' `awarded` is.
           claimed_by:s.claimed_by||'', result:s.result||'',
           tested_by:s.tested_by||'', tested_on:s.tested_on||''})),
    // `awarded`/`date` are server-written (see UAT_FIELD in the Python half) and
    // no input owns them — carried through verbatim so an unrelated edit to this
    // form can never clear a paid credit.
    uat_credits: (it.uat_credits||[]).map(c=>
      (typeof c === 'string')
        ? {player:c, awarded:false, date:''}
        : {player:c.player||'', awarded:!!c.awarded, date:c.date||''}),
    // Read-only in the panel. `comments` is append-only and is deliberately NOT
    // in FORM_FIELDS, so pruneEmpty() copies it through from the loaded idea
    // and only /api/idea-comment ever adds to it.
    comments: (it.comments||[]).map(c=>
      (typeof c === 'string')
        ? {author:'', date:'', text:c}
        : {author:c.author||'', date:c.date||'', text:c.text||''}),
  };
  renderHandoff();
}

// Capture the live textarea heights back into HO before anything that destroys
// the DOM (a re-render) or reads the model (a save) — otherwise a resize is lost.
function syncHandoffHeights(){
  const el = $('#handoff'); if(!el) return;
  const grab = (sel, key) => el.querySelectorAll(sel).forEach(t=>{
    const list = key==='step_h' ? HO.manual_steps : HO.design_questions;
    const item = list[+t.dataset.i]; if(!item) return;
    const h = Math.round(t.offsetHeight);
    item[key] = (h && h!==HO_DEFAULT_H) ? h : null;
  });
  grab('.ho-qt','question_h'); grab('.ho-qa','answer_h'); grab('.ho-st','step_h');
}

// The tester's half of a UAT step: who has it, what they found, and the two
// buttons that are the ONLY writes a role without `edit` can make to a step.
// Both post to their own endpoint rather than going through the form's Save,
// because a tester's /api/save is refused at the route table.
function uatStepBarHTML(s, i){
  const held = (s.claimed_by||'').trim();
  const mine = isMine(held);
  const stamp = (s.tested_by||'').trim()
    ? `<span class="small">reported by ${esc(s.tested_by)}${
         s.tested_on?' · '+esc(s.tested_on):''}</span>` : '';
  let claim = '';
  if (CAN('uat')){
    if (!held) claim = `<button type="button" class="ho-claim tester-ok"
        data-i="${i}" title="Tell everyone you are running this check">Claim</button>`;
    else if (mine || CAN('edit')) claim = `<button type="button"
        class="ho-release tester-ok" data-i="${i}"
        title="Hand it back to the pool">Release</button>`;
  }
  return `
    <div class="ho-uatbar">
      ${held ? `<span class="ho-chip${mine?' me':''}">claimed by ${esc(held)}</span>`
             : '<span class="small">unclaimed</span>'}
      ${claim}
      <span class="spacer"></span>
      ${stamp}
    </div>
    <textarea class="ho-sres tester-ok" data-i="${i}"
              placeholder="What happened when you ran it? (the admin reads this
before paying the merit)">${esc(s.result||'')}</textarea>
    ${CAN('uat') ? `<div class="ho-uatbar">
      <select class="ho-sresst tester-ok" data-i="${i}"
              title="What this run showed">
        <option value="wip"${s.status==='wip'?' selected':''}>Still checking</option>
        <option value="done"${s.status==='done'?' selected':''}>Passed</option>
        <option value="failed"${s.status==='failed'?' selected':''}>Failed</option>
      </select>
      <button type="button" class="ho-submit tester-ok" data-i="${i}"
              title="Send this result to the admin for review">Submit result</button>
      <span class="spacer"></span>
      ${ME() ? '' : '<span class="small bad">your account has no player name — '
                  + 'ask the admin to bind one before reporting</span>'}
    </div>` : ''}`;
}

// Append-only per-idea notes. Rendered for everyone, writable by anyone with
// `uat` (which is every role) -- it is how a tester, who has no `edit`, adds
// information to an item at all. There is no edit or delete: see _comment_write.
// Comments are escaped, never sanitized: testers and the sync bot both write
// them, and un-escaping to allow markup would be an injection hole in a field
// several roles can append to. So escape EVERYTHING first, then re-introduce
// exactly one thing: an <img> for a url on the rehosting host. Nothing else can
// come back, because nothing else survives esc().
//
// The host allowlist is the security property, not a convenience. Discord CDN
// urls are deliberately NOT on it: they are signed and expire within a day, so
// an <img> pointing at one shows a broken image a day later. nwnbot rehosts to
// IMAGE_HOSTS instead, which is why those links are durable.
// The single allowed host. Hardcoded on purpose -- this allowlist IS the
// security property. Discord CDN urls are deliberately absent: they are signed
// and expire within a day, so an <img> pointing at one is a broken image
// tomorrow. nwnbot rehosts here instead, which is what makes these durable.
//
// Safe against esc(): a rehosted key is hex, slashes and ".webp", so it
// contains nothing esc() rewrites. A url with & or " would not survive
// escaping intact and simply would not match, which fails closed.
const IMAGE_RE = /(^|\s)(https:\/\/img\.homerslotr\.com\/[^\s<>"']+?\.(?:webp|png|jpe?g|gif))(?=$|\s)/gi;

function commentText(text){
  const safe = esc(text || '');
  return safe.replace(IMAGE_RE, (m, lead, url) =>
    lead + '<a href="' + url + '" target="_blank" rel="noopener noreferrer">' +
    '<img src="' + url + '" alt="" loading="lazy" class="ho-cimg"></a>');
}

// A mirrored Discord note carries its provenance twice: `author` is the bot
// ("Sync Bot") and the body opens with the `Discord — {author} in {thread}
// ({url}):` header. Rendering both buries the one line that matters -- who said
// what -- under plumbing, so the header is parsed off (splitDiscordComment) and
// its author replaces the bot's name. Presentation only: the stored text is
// untouched, and a note whose header does not parse renders exactly as before.
function commentsHTML(){
  const rows = (HO.comments||[]).map(c=>{
    const d = splitDiscordComment(c.text);
    const im = splitImages(d.body);
    const who = d.who || c.author || '—';
    const shots = im.imgs.map(u=>`<a href="${esc(u)}" target="_blank"
        rel="noopener noreferrer"><img src="${esc(u)}" alt=""
        loading="lazy" class="ho-cimg"></a>`).join('');
    // A screenshot the bot could not rehost is named rather than dropped, so
    // "this report had a picture" survives even when the picture does not.
    const missing = im.lost.map(x=>`<p class="small">Screenshot: ${esc(x)}</p>`).join('');
    return `
    <div class="ho-item">
      <div class="ho-row"><b style="flex:1">${esc(who)}</b>
        <span class="small">${esc(c.date||'')}</span></div>
      <div class="ho-ctext">${commentText(im.text)}${shots}${missing}</div>
    </div>`;
  }).join('');
  return `
    <label style="margin-top:10px">Notes &amp; findings
      ${(HO.comments||[]).length?`<span class="ho-badge">${HO.comments.length}</span>`:''}
      <span class="small">(append-only — once added, a note stays. Notes
        mirrored from the idea's Discord thread are shown on the public
        roadmap; a note you type here is not)</span></label>
    ${rows||'<p class="small">None.</p>'}
    ${CAN('uat') ? `<textarea id="ho_ctext" class="tester-ok"
        placeholder="Add a note — repro details, a side effect you spotted, anything
the builder should know"></textarea>
      <button type="button" id="ho_addc" class="tester-ok">+ Add note</button>` : ''}`;
}

function renderHandoff(){
  const el = $('#handoff'); if(!el) return;
  syncHandoffHeights();
  const open = HO.design_questions.filter(q=>q.status==='open').length;
  const blocked = HO.manual_steps.filter(isOpenBlocker).length;
  const todo = HO.manual_steps.filter(s=>s.status!=='done').length;
  const failed = HO.manual_steps.filter(isFailed).length;
  const qs = HO.design_questions.map((q,i)=>`
    <div class="ho-item ${q.status==='open'?'ho-open':'ho-done'}">
      <div class="ho-row">
        <select class="ho-qs" data-i="${i}">
          <option value="open"${q.status==='open'?' selected':''}>Open</option>
          <option value="answered"${q.status==='answered'?' selected':''}>Answered</option>
        </select>
        <button type="button" class="ho-del" data-kind="q" data-i="${i}"
                title="Delete this question">&times;</button>
      </div>
      <textarea class="ho-qt" data-i="${i}" style="height:${hpx(q.question_h)}"
                placeholder="The blocking question">${esc(q.question)}</textarea>
      <textarea class="ho-qa" data-i="${i}" style="height:${hpx(q.answer_h)}"
                placeholder="Your answer (fill in, then set Answered)">${esc(q.answer||'')}</textarea>
    </div>`).join('');
  // Failed first (it needs another code change), then blockers, then anything
  // unfinished, then completed steps.
  const order = HO.manual_steps
    .map((s,i)=>[i,s])
    .sort((a,b)=>(isFailed(b[1])-isFailed(a[1]))
              || (isOpenBlocker(b[1])-isOpenBlocker(a[1]))
              || ((a[1].status==='done')-(b[1].status==='done')));
  const ms = order.map(([i,s])=>`
    <div class="ho-item ${isOpenBlocker(s)?'ho-block'
        :(isFailed(s)?'ho-fail':(s.status==='done'?'ho-done':''))}">
      <div class="ho-row">
        <select class="ho-ss" data-i="${i}">
          ${STEP_ORDER.map(v=>
            `<option value="${v}"${s.status===v?' selected':''}>${STEP_LABEL[v]}</option>`).join('')}
        </select>
        <select class="ho-sk" data-i="${i}"
                title="Which queue this step belongs to">
          ${STEP_KINDS.map(k=>
            `<option value="${k}"${s.kind===k?' selected':''}>${k}</option>`).join('')}
        </select>
        <label class="ho-flag" title="Holds the item back until Complete">
          <input type="checkbox" class="ho-sb" data-i="${i}"${s.blocker?' checked':''}>
          Blocker</label>
        <button type="button" class="ho-del" data-kind="s" data-i="${i}"
                title="Delete this step">&times;</button>
      </div>
      ${s.kind==='uat' ? `<input class="ho-sr" list="ho_testers" data-i="${i}"
                 placeholder="who can test? (any, wizard 43+, level 60 melee…)"
                 value="${esc(s.tester||'')}">` : ''}
      <textarea class="ho-st" data-i="${i}"
                style="height:${hpx(s.step_h)}">${esc(s.step)}</textarea>
      ${s.kind==='uat' ? uatStepBarHTML(s, i) : ''}
    </div>`).join('');
  const paid = HO.uat_credits.filter(c=>c.awarded).length;
  const uc = HO.uat_credits.map((c,i)=>`
    <div class="ho-item ${c.awarded?'ho-done':''}">
      <div class="ho-row">
        <b style="flex:1">${esc(c.player)}</b>
        ${c.awarded
          ? `<span class="small">paid +1${c.date?' · '+esc(c.date):''}</span>
             <button type="button" class="ho-uatr" data-i="${i}"
                     title="Take the merit back">Revoke</button>`
          : `<button type="button" class="ho-uata" data-i="${i}"
                     title="Credit 1 merit in the live merit database">Award +1</button>`}
        <button type="button" class="ho-del" data-kind="u" data-i="${i}"
                title="Remove this validator">&times;</button>
      </div>
    </div>`).join('');
  const gates = [];
  if(open) gates.push(`${open} unanswered design question${open>1?'s':''}`);
  if(blocked) gates.push(`${blocked} unfinished blocker step${blocked>1?'s':''}`);
  el.innerHTML = `
    <div class="ho-panel">
      <div class="ho-head">Admin hand-off <span class="small">(internal — never shown
        on the public roadmap)</span></div>
      <label>Design questions ${open?`<span class="ho-badge">${open} open</span>`:''}</label>
      ${qs||'<p class="small">None.</p>'}
      <button type="button" id="ho_addq">+ Add question</button>
      <label style="margin-top:10px">Manual steps
        ${todo?`<span class="ho-badge">${todo} to do</span>`:''}
        ${blocked?`<span class="ho-badge">${blocked} blocking</span>`:''}
        ${failed?`<span class="ho-badge bad">${failed} failed</span>`:''}</label>
      <datalist id="ho_testers">${knownTesters().map(t=>
        `<option value="${esc(t)}">`).join('')}</datalist>
      ${ms||'<p class="small">None.</p>'}
      <button type="button" id="ho_adds">+ Add step</button>
      <label style="margin-top:10px">UAT validators
        ${paid?`<span class="ho-badge">${paid} paid</span>`:''}
        <span class="small">(1 merit each — anyone who helped verify the fix,
        not just the reporter)</span></label>
      ${uc||'<p class="small">None.</p>'}
      <button type="button" id="ho_addu">+ Add validator</button>
      ${commentsHTML()}
      ${gates.length?`<p class="small ho-gate">Autopilot will not resume this item:
        ${gates.join(' and ')}.</p>`:''}
    </div>`;
  $('#ho_addq').onclick = ()=>{
    HO.design_questions.push({question:'', status:'open', answer:null}); renderHandoff(); };
  $('#ho_adds').onclick = ()=>{
    HO.manual_steps.push({step:'', status:'open', kind:'admin', blocker:false,
                          tester:''}); renderHandoff(); };
  $('#ho_addu').onclick = ()=>addUatValidator();
  // Paying a UAT credit writes the shared merit DB. Adding and removing the
  // credit itself stays available to everyone -- only the payment is gated.
  el.querySelectorAll('.ho-uata, .ho-uatr').forEach(b=>{
    if (!CAN('merit')){
      b.disabled = true;
      b.title = 'Only an administrator can award or revoke merit';
    }
  });
  el.querySelectorAll('.ho-uata').forEach(b=>b.onclick = e=>
    uatAward(HO.uat_credits[+e.target.dataset.i].player, false));
  el.querySelectorAll('.ho-uatr').forEach(b=>b.onclick = e=>
    uatAward(HO.uat_credits[+e.target.dataset.i].player, true));
  el.querySelectorAll('.ho-qs').forEach(s=>s.onchange = e=>{
    HO.design_questions[+e.target.dataset.i].status = e.target.value; renderHandoff(); });
  el.querySelectorAll('.ho-ss').forEach(s=>s.onchange = e=>{
    HO.manual_steps[+e.target.dataset.i].status = e.target.value; renderHandoff(); });
  // Changing the kind re-renders: the tester input only exists on a uat step.
  el.querySelectorAll('.ho-sk').forEach(s=>s.onchange = e=>{
    HO.manual_steps[+e.target.dataset.i].kind = e.target.value; renderHandoff(); });
  el.querySelectorAll('.ho-sb').forEach(c=>c.onchange = e=>{
    HO.manual_steps[+e.target.dataset.i].blocker = e.target.checked; renderHandoff(); });
  // Mutate in place on input; do NOT re-render (it would steal focus mid-typing).
  el.querySelectorAll('.ho-qt').forEach(t=>t.oninput = e=>{
    HO.design_questions[+e.target.dataset.i].question = e.target.value; });
  el.querySelectorAll('.ho-qa').forEach(t=>t.oninput = e=>{
    HO.design_questions[+e.target.dataset.i].answer = e.target.value; });
  el.querySelectorAll('.ho-st').forEach(t=>t.oninput = e=>{
    HO.manual_steps[+e.target.dataset.i].step = e.target.value; });
  el.querySelectorAll('.ho-sr').forEach(t=>t.oninput = e=>{
    HO.manual_steps[+e.target.dataset.i].tester = e.target.value; });
  el.querySelectorAll('.ho-sres').forEach(t=>t.oninput = e=>{
    HO.manual_steps[+e.target.dataset.i].result = e.target.value; });
  // The three tester writes. Each posts a single step (or one comment) to its
  // own endpoint and then reloads, rather than joining the form's Save: a
  // tester has no `edit`, so /api/save would refuse them at the route table.
  el.querySelectorAll('.ho-claim').forEach(b=>b.onclick = e=>
    uatClaim(+e.target.dataset.i, false));
  el.querySelectorAll('.ho-release').forEach(b=>b.onclick = e=>
    uatClaim(+e.target.dataset.i, true));
  el.querySelectorAll('.ho-submit').forEach(b=>b.onclick = e=>
    uatSubmit(+e.target.dataset.i));
  const addc = $('#ho_addc');
  if (addc) addc.onclick = ()=>addComment();
  el.querySelectorAll('.ho-del').forEach(b=>b.onclick = e=>{
    const i = +e.target.dataset.i;
    syncHandoffHeights();
    if(e.target.dataset.kind==='q') HO.design_questions.splice(i,1);
    else if(e.target.dataset.kind==='u'){
      if(HO.uat_credits[i].awarded &&
         !confirm('“'+HO.uat_credits[i].player+'” has already been paid for this.'
           + '\n\nRemoving the row does NOT take the merit back — use Revoke '
           + 'for that. Remove anyway?')) return;
      HO.uat_credits.splice(i,1);
    }
    else HO.manual_steps.splice(i,1);
    renderHandoff(); });
  // The panel re-renders itself on every change, which resurrects the controls
  // select() disabled. Re-lock here or a read-only session gets a live form back
  // the first time anything in the panel redraws.
  lockFormIfReadOnly();
}

// ---- folding a server-side step write back into the open form -------------
// /api/uat-claim, /api/uat-result and /api/step-status each write ONE step
// straight to roadmap.yaml and hand back the server's copy of the idea. The open
// form has to take those fields WITHOUT being rebuilt: initHandoff() (and worse,
// a full load()) discards every unsaved edit in the hand-off panel, and because
// these writes also re-baseline formSnapshot the loss was silent -- the
// unsaved-changes guard had already been told the form was clean.
const STEP_SERVER_FIELDS = ['status','claimed_by','result','tested_by','tested_on'];

// Locate the working copy of a step the server just wrote. Index first (nothing
// reorders steps), falling back to a text match so an unsaved insert or delete
// in the panel can't land the merge on the wrong row.
function hoStepFor(index, src){
  const text = ((typeof src === 'string' ? src : src.step) || '').trim();
  const at = HO.manual_steps[index];
  if (at && (at.step||'').trim() === text) return at;
  const hit = HO.manual_steps.find(s=>(s.step||'').trim() === text);
  return hit || at || null;
}

// `fields` defaults to the tester-owned half of a step; /api/step-status also
// moves kind and tester, so it passes those in.
function mergeServerIdea(idea, fields){
  if (!HO || !idea || !selRef || selRef.id !== idea.id) return false;
  const wasClean = !isDirty();
  const keys = fields || STEP_SERVER_FIELDS;
  (idea.manual_steps||[]).forEach((src,i)=>{
    if (typeof src === 'string') return;
    const dst = hoStepFor(i, src);
    if (dst) keys.forEach(k=>{ dst[k] = src[k] || (k==='blocker' ? false : ''); });
  });
  // A credit the server added (uat-result pays the tester in) is appended;
  // validators picked here and not yet saved stay where they are.
  const have = new Set(HO.uat_credits.map(c=>(c.player||'').toLowerCase()));
  (idea.uat_credits||[]).forEach(c=>{
    const player = ((typeof c === 'string') ? c : c.player) || '';
    if (!player || have.has(player.toLowerCase())) return;
    have.add(player.toLowerCase());
    HO.uat_credits.push({player, awarded:!!(c.awarded), date:(c.date||'')});
  });
  // Comments are append-only and server-owned; the panel only displays them.
  HO.comments = (idea.comments||[]).map(c=>
    (typeof c === 'string')
      ? {author:'', date:'', text:c}
      : {author:c.author||'', date:c.date||'', text:c.text||''});
  renderHandoff();
  // Re-baseline only when there was nothing to lose. A form that WAS dirty must
  // stay dirty, or the guard goes blind again and the next navigation drops the
  // edits without asking.
  if (wasClean) formSnapshot = snapshot();
  return true;
}

// ---- The tester lane: claim, report, comment ------------------------------
// All three go through one helper because they share a contract: one narrow
// write, then reload so the page shows what the server actually stored (these
// endpoints stamp fields the browser is not allowed to choose).
async function testerWrite(url, body, ok){
  const idea = DATA.ideas[sel]; if (!idea) return;
  try {
    const r = await api(url, {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify(Object.assign({id: idea.id}, body))});
    const d = await r.json();
    if (!d.ok){
      banner('bad', (d.errors||[d.message||'refused']).join(' '));
      return;
    }
    banner('ok', d.message || ok);
    // Take the server's copy of the idea -- it may have moved the status, added
    // a uat_credits row and stamped tested_by/tested_on in one write -- but fold
    // it into the OPEN FORM rather than reloading the page's document. The
    // reload that used to stand here rebuilt the form from disk and so threw
    // away every edit the admin had not saved yet (steps just ticked done, a
    // half-written note, a changed status), with no prompt, because claiming a
    // check is not a navigation and never went through guard().
    if (d.idea) Object.assign(idea, d.idea);
    baseVersion = d.version || baseVersion;
    if (d.hashes && baseHashes) Object.assign(baseHashes, d.hashes);
    mergeServerIdea(idea);
    renderList();
  } catch(e){ banner('bad', 'write failed: '+e.message); }
}

function uatClaim(i, release){
  const s = HO.manual_steps[i]; if(!s) return;
  testerWrite('/api/uat-claim', {index:i, step:(s.step||'').trim(),
                                 release: !!release},
              release ? 'Released.' : 'Claimed.');
}

function uatSubmit(i){
  const s = HO.manual_steps[i]; if(!s) return;
  const el = $('#handoff');
  const sel_ = el && el.querySelector('.ho-sresst[data-i="'+i+'"]');
  testerWrite('/api/uat-result',
              {index:i, step:(s.step||'').trim(),
               status: sel_ ? sel_.value : 'wip',
               result: (s.result||'').trim()},
              'Result recorded.');
}

function addComment(){
  const box = $('#ho_ctext'); if(!box) return;
  const text = box.value.trim();
  if (!text){ banner('err','Write something first.'); return; }
  testerWrite('/api/idea-comment', {text}, 'Note added.');
}

// ---- UAT validators: add a player, and pay/take back their 1 merit --------
// A UAT credit is independent of who reported the idea, so the picker is the
// whole meritdb roster (a tester may never have submitted anything), not the
// roadmap's own player list.
async function addUatValidator(){
  let res = {};
  try { res = await (await api('/api/meritplayers')).json(); } catch(e){ res={}; }
  const rows = res.rows || [];
  if (!rows.length){
    banner('bad', 'No merit database players to choose from'
      + (res.reason ? ' — '+res.reason : '') + '.');
    return;
  }
  const taken = new Set(HO.uat_credits.map(c=>(c.player||'').toLowerCase()));
  modalHTML(`<h2>Who helped validate this?</h2>
    <p class="small">They get <b>1 merit</b> for verifying the fix — whether or not
      they reported it. Add as many validators as you like; each is paid once.</p>
    <input id="uv_q" placeholder="Filter by name…" style="width:100%">
    <div id="uv_list" class="picklist"></div>
    <div class="bar"><span class="spacer"></span><button id="uv_close">Cancel</button></div>`);
  const draw = ()=>{
    const q = ($('#uv_q').value||'').toLowerCase();
    const hits = rows.filter(r=>!q || (r.name||'').toLowerCase().includes(q));
    $('#uv_list').innerHTML = hits.slice(0,200).map(r=>{
      const dupe = taken.has((r.name||'').toLowerCase());
      return `<div class="pick${dupe?' pick-off':''}" data-i="${rows.indexOf(r)}">
        <b>${esc(r.name||'(no name)')}</b>
        <span class="small">${dupe ? 'already listed'
          : 'balance '+r.balance+' · last login '+esc(r.last_login||'—')}</span></div>`;
    }).join('') || '<p class="small">No match.</p>';
    $('#uv_list').querySelectorAll('.pick').forEach(d=>{
      d.onclick = ()=>{
        const r = rows[+d.dataset.i];
        if (taken.has((r.name||'').toLowerCase())) return;
        closeModal();
        HO.uat_credits.push({player:r.name, awarded:false, date:''});
        renderHandoff();
      };
    });
  };
  $('#uv_q').oninput = draw;
  $('#uv_close').onclick = closeModal;
  draw();
  $('#uv_q').focus();
}

// Pay (or take back) one validator's merit. Like the submitter Award button,
// the live merit DB is written first and the YAML flag only moves if that
// succeeded — the server does both halves in one request.
function uatAward(who, revoke){
  const it = DATA.ideas[curIdx()]; if (!it) return;
  if (!confirm((revoke ? 'Take back the 1 merit point awarded to '
                       : 'Grant 1 merit point to ') + who
    + (revoke ? ' for validating this idea?' : ' for validating this idea?')
    + '\n\nThe game DB is written now; the roadmap only records it if that '
    + 'write succeeds.')) return;
  return commit(revoke ? '/api/uat-revoke' : '/api/uat-award', false,
                {stay:true, extra:{idea_id: it.id, player: who}});
}

// Drop blanks so an empty row never trips validation, and normalize answer.
function handoffOut(){
  syncHandoffHeights();
  const keepH = (o,src,keys)=>{ keys.forEach(k=>{ if(src[k]) o[k]=src[k]; }); return o; };
  const qs = HO.design_questions
    .filter(q=>(q.question||'').trim())
    .map(q=>keepH({question:q.question.trim(), status:q.status,
                   answer:(q.answer||'').trim()||null}, q, ['question_h','answer_h']));
  // `kind` is always emitted (normalize_step() defaults it anyway); `tester`
  // only when non-blank, matching normalize_step(), which drops a blank one.
  // HO_OWNED is everything the panel models — anything else on the step is a
  // key some other tool wrote, copied through verbatim the same way
  // pruneEmpty()/FORM_FIELDS does for an idea and emit_unknown() does in the
  // Python half. A save must never delete data it merely failed to recognise.
  const ms = HO.manual_steps
    .filter(s=>(s.step||'').trim())
    .map(s=>{
      const o = {};
      for (const k in s) if (HO_OWNED.indexOf(k)<0) o[k] = s[k];
      o.step = s.step.trim();
      o.status = s.status;
      o.kind = STEP_KINDS.indexOf(s.kind)>=0 ? s.kind : 'admin';
      o.blocker = !!s.blocker;
      const tester = (s.tester||'').trim();
      if (tester) o.tester = tester;
      // Emitted only when set, matching normalize_step()/emit_list_field(): a
      // step nobody has tested must serialize exactly as it did before these
      // fields existed, or every save churns the file.
      ['claimed_by','result','tested_by','tested_on'].forEach(k=>{
        const v = (s[k]||'').trim(); if (v) o[k] = v; });
      return keepH(o, s, ['step_h']);
    });
  const uc = HO.uat_credits
    .filter(c=>(c.player||'').trim())
    .map(c=>{ const o = {player:c.player.trim()};
              if(c.awarded) o.awarded = true;
              if(c.date) o.date = c.date;
              return o; });
  return {design_questions: qs.length?qs:null, manual_steps: ms.length?ms:null,
          uat_credits: uc.length?uc:null};
}

function readForm(){
  // Canonical value of each editor = whichever of its two views is active.
  const notes = RT.notes ? RT.notes.value() : '';
  const notes_h = RT.notes ? RT.notes.height() : 0;
  const impl = RT.impl ? RT.impl.value() : '';
  const impl_h = RT.impl ? RT.impl.height() : 0;
  const ho = handoffOut();
  return {
    id: $('#f_id').value.trim(),
    title: $('#f_title').value.trim(),
    group: $('#f_group').value,
    epic: $('#f_epic').value,
    status: $('#f_status').value,
    // Real boolean: pruneEmpty drops it when false so `hidden:` only ever
    // appears in the YAML on items that really are held back.
    hidden: $('#f_hidden').checked ? true : '',
    // Read-only here: no input owns it. It is set/cleared only by the Award and
    // Revoke buttons (which write meritdb first), so the form must carry the
    // live value straight through or an unrelated edit would silently clear it.
    merit_awarded: (selRef && selRef.merit_awarded) ? true : '',
    type: $('#f_type').value,
    player: $('#f_player').value.trim(),
    date: $('#f_date').value.trim(),
    commit: $('#f_commit').value.trim(),
    docs: $('#f_docs').value.trim(),
    notes: notes,
    notes_h: (notes && notes_h && notes_h!==NOTES_DEFAULT_H) ? notes_h : '',
    impl_notes: impl,
    impl_notes_h: (impl && impl_h && impl_h!==IMPL_DEFAULT_H) ? impl_h : '',
    dupe_of: $('#f_dupe').value.trim(),   // free text now, not a <select>
    // Internal admin-only fields, edited in the hand-off panel below Notes.
    design_questions: ho.design_questions,
    manual_steps: ho.manual_steps,
    uat_credits: ho.uat_credits,
  };
}

// Fields the form owns. Anything else an idea carries (a key written by some
// other tool that this editor doesn't model) is copied through from the loaded
// idea untouched — readForm() only knows about the form, so without this merge
// the unknown key would be gone before the save even leaves the browser.
// Mirrors emit_unknown()/serialize_ideas() in the Python half.
const FORM_FIELDS = ['id','title','group','epic','status','hidden','merit_awarded','type','player','date','commit','docs','notes','notes_h','impl_notes','impl_notes_h','dupe_of','design_questions','manual_steps','uat_credits'];
function pruneEmpty(o, src){
  const r={};
  for (const k of FORM_FIELDS)
    if (o[k]!=='' && o[k]!=null) r[k]=o[k];
  for (const k in (src||{}))
    if (!FORM_FIELDS.includes(k)) r[k]=src[k];
  return r;
}

// The realm's today (server.env TZ), served in DATA.vocab. The browser clock is
// the fallback only -- through the Cloudflare Tunnel it can be a day out from
// the timezone every other date in roadmap.yaml was stamped in.
function todayISO(){
  const t = DATA.vocab && DATA.vocab.today;
  if (t) return t;
  const d = new Date();
  const p = n => String(n).padStart(2,'0');
  return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate());
}

function banner(cls,msg){ const b=$('#banner'); b.className=cls;
  b.innerHTML = msg ? bannerText(msg) + BANNER_X : ''; }

// Banner text as HTML: escaped, with every quoted '<id>' that names a real idea
// turned into a link that opens it in its own tab (the validator's duplicate
// warnings quote ids this way). Anything else quoted stays plain text.
const BANNER_X = '<button class="bnr-x" title="Dismiss">×</button>';
function bannerText(msg){
  const ids = new Set(((DATA && DATA.ideas) || []).map(x=>x.id));
  return esc(msg).replace(/'([^'\s]+)'/g, (m, id) => ids.has(id)
    ? `'<button class="linkbtn" data-idea="${id}" title="Open ${id}">${id}</button>'`
    : m);
}

// Save-result banner. Warnings the user chose to ignore (exact text, kept per
// browser) are filtered out; an "Ignore these warnings" button sits after the
// "Warnings:" heading, and a "show again" link undoes it. Display only — the
// validator and roadmap-lint still see every warning.
const IGNWARN_LS = 'roadmap.ignoredWarnings';
function ignoredWarnings(){
  try { return new Set(JSON.parse(localStorage.getItem(IGNWARN_LS) || '[]')); }
  catch(e){ return new Set(); }
}
function setIgnoredWarnings(set){
  try { localStorage.setItem(IGNWARN_LS, JSON.stringify([...set])); } catch(e){}
}
let lastSaveBanner = null;
function saveBanner(head, warnings, tail){
  lastSaveBanner = {head, warnings, tail};
  const ign = ignoredWarnings();
  const all = warnings || [];
  const shown = all.filter(w => !ign.has(w));
  const hidden = all.length - shown.length;
  const b = $('#banner');
  b.className = shown.length ? 'warn' : 'ok';
  let html = bannerText(head);
  if (shown.length)
    html += '\n\nWarnings: <button class="linkbtn" data-bnr="ignore">'
      + 'Ignore these warnings</button>\n• '
      + shown.map(bannerText).join('\n• ');
  if (hidden)
    html += `\n<span class="bnr-ign">${hidden} ignored warning${hidden===1?'':'s'} — `
      + '<button class="linkbtn" data-bnr="unignore">show again</button></span>';
  if (tail) html += '\n\n' + bannerText(tail);
  b.innerHTML = html + BANNER_X;
}

document.addEventListener('click', e=>{
  const b = $('#banner'); if (!b || !b.contains(e.target)) return;
  const btn = e.target.closest('button'); if (!btn) return;
  if (btn.classList.contains('bnr-x')){ b.className=''; b.innerHTML=''; lastSaveBanner=null; return; }
  if (btn.dataset.idea){ openIdea(btn.dataset.idea); return; }
  const s = lastSaveBanner;
  if (btn.dataset.bnr === 'ignore' && s){
    const ign = ignoredWarnings(); s.warnings.forEach(w=>ign.add(w));
    setIgnoredWarnings(ign); saveBanner(s.head, s.warnings, s.tail);
  } else if (btn.dataset.bnr === 'unignore'){
    setIgnoredWarnings(new Set());
    if (s) saveBanner(s.head, s.warnings, s.tail);
  }
});

// ---- unsaved-changes guard ----------------------------------------------
// The form lives entirely in the DOM until Save folds it into DATA, so anything
// that re-renders or hides it silently threw the edits away. Every navigation
// that would do that goes through guard().
function snapshot(){
  const i = curIdx();
  return (i>=0 && inIdeaForm())
    ? JSON.stringify(pruneEmpty(readForm(), DATA.ideas[i])) : null;
}
function isDirty(){
  // Fails open on purpose. If the comparison itself breaks (a half-rendered
  // form, an editor that hasn't initialised), the answer must be "not dirty":
  // a guard that throws would silently swallow every click and strand you on
  // one idea, which is far worse than losing the prompt.
  try {
    const now = snapshot();
    return now!==null && formSnapshot!==null && now!==formSnapshot;
  } catch(e){
    console.error('unsaved-changes check failed; treating form as clean', e);
    return false;
  }
}
// Run `action`, but if the open form has unsaved edits, ask first. `action`
// must resolve its target by id, not index: Save reloads the file first.
function guard(action){
  if (!isDirty()) return action();
  const it = DATA.ideas[curIdx()] || {};
  try {
  modalHTML(`<h2>Unsaved changes</h2>
    <p>“${esc(it.title || it.id || 'this idea')}” has edits that have not been
       written to roadmap.yaml.</p>
    <div class="bar">
      <button class="primary" id="g_save">Save and continue</button>
      <button class="danger" id="g_discard">Discard and continue</button>
      <span class="spacer"></span>
      <button id="g_cancel">Cancel — stay here</button>
    </div>`);
  $('#g_cancel').onclick = closeModal;
  $('#g_discard').onclick = ()=>{ closeModal(); formSnapshot=null; action(); };
  $('#g_save').onclick = async ()=>{
    closeModal();
    // Only navigate if the save actually landed — a validation error or a
    // write conflict must leave the edits on screen to be fixed.
    if (await commit('/api/save', false, {stay:true})) action();
  };
  } catch(e){
    // Same rule as isDirty(): if the prompt can't be shown, navigate anyway.
    console.error('unsaved-changes prompt failed; navigating anyway', e);
    action();
  }
}

// An uncaught error used to disappear into the console — invisible when the
// symptom is "the pane just stopped updating". Put it on screen.
window.addEventListener('error', e=>{
  try { banner('bad', 'JavaScript error: ' + (e.message || e.error)
    + (e.lineno ? ' (line '+e.lineno+')' : '')
    + '\nThe page may be in a bad state — reload it.'); } catch(_){}
});
window.addEventListener('unhandledrejection', e=>{
  try { banner('bad', 'JavaScript error (async): '
    + ((e.reason && e.reason.message) || e.reason)); } catch(_){}
});
// Open an idea after a possible reload: prefer its id, fall back to the row
// index for a brand-new idea that has no id yet.
function selectById(id, idx){
  if (id) return openIdea(id);
  const it = DATA.ideas[idx]; if (it && it.id) openIdea(it.id);
}
window.addEventListener('beforeunload', e=>{
  if (isDirty()){ e.preventDefault(); e.returnValue=''; }
});

// opts.stay  — accepted and ignored; kept because several call sites pass it.
//              Save always holds the idea it just saved (see the tail of this
//              function).
// opts.extra — extra body fields for the endpoint (/api/award, /api/revoke).
// Returns true when the save landed.
async function commit(endpoint, force, opts){
  opts = opts || {};
  let keepId = (sel>=0 && DATA.ideas[sel]) ? DATA.ideas[sel].id : null;
  // In an idea tab, fold the open form's edits into DATA before sending. From
  // the board there is no live form, so skip this (moveToStatus already
  // mutated the idea in place).
  if (inIdeaForm()){
    // Resolve the open idea by identity, never by the (possibly stale) index.
    const idx = curIdx();
    if (idx < 0){
      banner('bad', 'The idea you were editing is no longer in the loaded file '
        + '(it was reloaded or removed elsewhere). Nothing was saved — reload '
        + 'the page and redo this edit.');
      return false;
    }
    // Renaming an idea onto another idea's id would overwrite that one here in
    // the browser and only fail server-side — by which point the overwritten
    // item has vanished from the page. Refuse up front instead.
    const formId = $('#f_id').value.trim();
    const clash = DATA.ideas.findIndex((x,j)=>j!==idx && x.id && x.id===formId);
    if (clash >= 0){
      banner('bad', 'Another idea already uses the id "'+formId+'" ("'
        + (DATA.ideas[clash].title||'') + '"). Nothing was saved — give this '
        + 'one a unique id.');
      return false;
    }
    sel = idx;   // re-sync the list highlight with what we are actually writing
    DATA.ideas[idx] = pruneEmpty(readForm(), DATA.ideas[idx]);
    selRef = DATA.ideas[idx];
    keepId = DATA.ideas[idx].id || keepId;   // follow a renamed id
  }
  // Group is mandatory. gen-roadmap.py refuses a blank one too, but its
  // validation is WHOLE-FILE: one ungrouped idea would block every save,
  // including saves of items you never touched, behind an error naming an id
  // that is not on screen. Catch it here, name it, and jump to it.
  const missing = DATA.ideas.filter(x=>!(x.group||'').trim());
  if (missing.length){
    const first = DATA.ideas.indexOf(missing[0]);
    banner('bad', missing.length === 1
      ? 'Pick a group for "' + (missing[0].title || missing[0].id || 'this idea')
        + '" before saving.'
      : missing.length + ' ideas have no group: '
        + missing.map(x=>'"'+(x.title||x.id||'(untitled)')+'"').join(', ')
        + '. Every idea needs one before anything can be saved.');
    if (first>=0) openIdea(DATA.ideas[first].id);
    return false;
  }
  const r = await api(endpoint, {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify(Object.assign(
      {ideas: DATA.ideas, groups: DATA.vocab.groups,
       players: DATA.vocab.players, epics: DATA.vocab.epics,
       base_version: baseVersion, base_hashes: baseHashes,
       base_vocab: baseVocab, force: !!force}, opts.extra||{}))});
  const res = await r.json();
  if (res.version) baseVersion = res.version;   // rebase our baseline
  if (res.conflict){ conflictBanner(endpoint, res.message); return false; }
  if (!res.ok){
    banner('bad', 'Not saved:\n• ' + (res.errors||['unknown error']).join('\n• ')
      + (res.warnings&&res.warnings.length ? '\n\nWarnings:\n• '+res.warnings.join('\n• '):''));
    // A failed merit award/revoke still writes the file (with the status put
    // back), so re-read it rather than leave the page showing a state the file
    // never had.
    if (res.reverted !== undefined){ await load(); reselect(keepId); }
    return false;
  }
  saveBanner(res.message || 'Saved.', res.warnings, res.output);
  await load();
  if (!inIdeaForm()) return true;
  // Save holds the idea you saved. It used to advance to the next row of the
  // *filtered, sorted* list instead — behaviour inherited from the old
  // list+form layout, where the form was a viewport onto a list. In a tabbed
  // workspace a tab is a document, so that reads as "Save sent me to a random
  // idea", and on a brand-new idea it really is arbitrary: the fresh row is
  // unshifted at index 0 with a blank id, so "the next visible row" is
  // whatever the current filter and sort happen to put after it — or nothing
  // at all, leaving an empty pane, when the new row is not in the view.
  reselect(keepId);
  return true;
}

// Re-select an idea by id after a reload (indices shift when the file is
// re-read, so nothing may be held across a load() but the id).
function reselect(id){
  const i = id ? DATA.ideas.findIndex(x=>x.id===id) : -1;
  if (i>=0) retargetIdeaTab(id);
  else { sel=-1; selRef=null; formSnapshot=null; renderList();
         const f=$('#form'); if (f) f.innerHTML=''; }
}

// Point the ACTIVE idea tab at a different idea: a brand new idea getting its
// real id on its first save, or a rename. A tab's key is its identity,
// so this re-keys the tab rather than only redrawing inside it — otherwise the
// tab would answer to the wrong `#idea-…` route and open a duplicate next time.
function retargetIdeaTab(id){
  const t = activeTab(); if (!t || t.kind !== 'idea') return;
  const dup = TABS.find(x => x !== t && x.key === ideaKey(id));
  if (dup){                       // that idea already has a tab — go there
    const i = TABS.indexOf(t);
    TABS.splice(i, 1); t.pane.remove(); activeKey = null;
    activate(dup.key); renderTab(dup); return;
  }
  t.key = ideaKey(id); t.ref = id; t.obj = null; t.title = ideaTitle(id);
  activeKey = t.key;
  renderTab(t);
  renderTabBar();
  history.replaceState(null, '', keyToRoute(t.key));
  recordVisit(t);
}

// External-edit conflict: the file changed on disk since we loaded it. Offer to
// Reload the latest (losing in-page edits) or Force-overwrite it.
function conflictBanner(endpoint, conflictMsg){
  const b=$('#banner'); b.className='warn';
  b.innerHTML=BANNER_X;
  const msg=document.createElement('div');
  msg.textContent = conflictMsg
    || '⚠ roadmap.yaml changed on disk since you opened it (external edit '
       + 'detected). Reload to pull those changes, or Force save to overwrite them.';
  const bar=document.createElement('div'); bar.className='bar';
  const reload=document.createElement('button'); reload.textContent='Reload latest';
  reload.onclick=()=>{ b.className=''; b.textContent=''; load(); };
  const forceb=document.createElement('button'); forceb.className='danger';
  forceb.textContent='Force save (overwrite)';
  forceb.onclick=()=>commit(endpoint, true);
  bar.appendChild(reload); bar.appendChild(forceb);
  b.appendChild(msg); b.appendChild(bar);
}

function move(dir){
  const i = curIdx(); if (i<0) return;
  DATA.ideas[i] = pruneEmpty(readForm(), DATA.ideas[i]);
  const j = i+dir; if (j<0||j>=DATA.ideas.length) return;
  [DATA.ideas[i],DATA.ideas[j]]=[DATA.ideas[j],DATA.ideas[i]];
  sel=j; renderList(); select(sel);
  banner('warn','Moved in the editor. Click Save to write the new file order.');
}

async function del(){
  const i = curIdx(); if (i<0) return;
  const title = (DATA.ideas[i] || {}).title || (DATA.ideas[i] || {}).id || '';
  if (!confirm('Delete this idea from the backlog?')) return;
  DATA.ideas.splice(i,1);
  sel = -1; selRef = null; formSnapshot = null;
  renderList(); renderBoard();
  // The tab was a view onto an idea that no longer exists, so it goes too.
  const t = activeTab();
  if (t && t.kind === 'idea'){ t.fixed = false; forceCloseTab(t.key); }
  // ...and then SAVE, rather than asking for a second click.
  //
  // This used to stop here and say "Click Save to write it to roadmap.yaml".
  // Save lives on the idea form, which the two lines above just closed, so the
  // instruction named a button that was no longer on the page: the only way to
  // persist the delete was to open some unrelated idea and save from there.
  // The confirm above IS the confirmation; a second, unreachable one is not a
  // safeguard. commit() skips the form-folding when no idea form is open, so
  // this posts the array exactly as it now stands.
  if (await commit('/api/save')){
    banner('ok', 'Deleted "' + title + '" from roadmap.yaml.');
  } else {
    // commit() has already explained why. Say what it means for the page: the
    // browser's copy no longer matches the file, so a reload is the honest fix
    // rather than leaving a half-applied state to be saved later by accident.
    banner('bad', 'Not deleted — the save failed. Reload the page; the item is '
      + 'still in roadmap.yaml.');
  }
}

// closeTab() routes through guard(); this is the path for a tab whose idea is
// already gone, where there is nothing left to prompt about.
function forceCloseTab(key){
  const t = tabFor(key); if (!t) return;
  const i = TABS.indexOf(t); TABS.splice(i, 1); t.pane.remove();
  if (activeKey === key){
    activeKey = null;
    const next = TABS[Math.min(i, TABS.length-1)] || TABS[0];
    if (next) activate(next.key);
  } else renderTabBar();
}

$('#add').onclick = ()=>guard(()=>{
  // Group starts BLANK, not at groups[0]. Defaulting to the first group meant a
  // forgotten picker filed the idea under whatever sorts first (Forge &
  // Crafting) and looked deliberate -- a wrong group is invisible in a way an
  // empty one is not. Blank is refused on save (checkGroups + gen-roadmap's
  // group check), so it has to be chosen rather than merely left alone.
  const fresh = {id:'', title:'', group:'', status:'planned', date: todayISO()};
  DATA.ideas.unshift(fresh);
  // A new idea has no id yet, so it has no `idea:<id>` key to be filed under.
  // It gets the reserved `idea:__new__` key and is tracked by OBJECT identity
  // until its first save, at which point retargetIdeaTab() re-keys the tab to
  // the real id.
  forceCloseTab('idea:__new__');
  const t = openTab('idea:__new__');
  t.obj = fresh; t.title = '(new idea)';
  renderTab(t); renderTabBar();
  renderList(); renderBoard();
  banner('warn','New idea added. Pick a group, give it a unique id + title, '
    + 'then Save.');
});

// ---- group / player management modals -----------------------------------
const escAmp = s => s.replace(/&/g,'&amp;');          // store titles in YAML form
const dispAmp = s => (s||'').replace(/&amp;/g,'&');   // ...show them un-escaped
// Panel renderers (the ten that used to be left-pane buttons opening the one
// shared #modalbox) write through here. In a panel TAB the markup goes into
// that tab's pane; with no panel tab active — guard(), the confirm dialogs —
// it falls back to the real modal, which is what those genuinely are.
function panelHTML(html){
  const pane = RENDER_TARGET;
  if (!pane) return modalHTML(html);
  if (!TABS.some(t=>t.pane === pane)) return;   // the tab was closed mid-fetch
  pane.innerHTML = html;
  applyCapabilities(pane);
}
// The Close button a panel draws for itself: closes the tab it is in, or the
// modal when it is one.
function closePanel(){
  if (RENDER_TARGET) closeTab(activeKey); else closeModal();
}


// ---- Thread links ---------------------------------------------------------
// Which existing Discord thread is each roadmap idea already tracking?
//
// Both sides predate the bot: 37 forum threads, 423 ideas, and not one idea
// carried a `discord` field. Until they do, both directions duplicate - a
// backfill opens a second thread for work that already has one, and an inbound
// sync mints a second idea for a report already logged.
//
// Proposals come from nwnbot (token shortlist, then the local model judges it)
// and land in thread-links.json. Confirming writes `discord` onto the idea,
// which is all it takes: both planners fall back to that field.
//
// Nothing here is automatic. A wrong link posts one player's status updates and
// merit announcements into another player's thread.
let LINKS = null;
let linkFilter = 'open';

function linkCandidate(row, c){
  const agrees = c.llm === 'same';
  const blocked = c.gone || c.taken;
  const why = c.why ? `<div class="small lwhy">${esc(c.why)}</div>` : '';
  return `<div class="lcand${agrees ? ' agrees' : ''}">
    <div class="lcmeta">
      <a class="id" href="#idea-${esc(c.id)}">${esc(c.id)}</a>
      <span class="score">${(typeof c.score === 'number' ? c.score.toFixed(2) : '')}</span>
      ${c.llm ? `<span class="chip ${agrees ? 'ok' : ''}">model: ${esc(c.llm)}</span>` : ''}
      ${c.status ? `<span class="chip">${esc(c.status)}</span>` : ''}
      ${c.shipped ? '<span class="chip">shipped</span>' : ''}
      ${c.gone ? '<span class="chip warn">no longer in the roadmap</span>' : ''}
      ${c.taken ? '<span class="chip warn">already linked elsewhere</span>' : ''}
    </div>
    <div class="lctitle">${esc(c.title || '')}</div>
    ${why}
    <button class="pick" data-act="link" data-thread="${esc(row.thread_id)}"
      data-idea="${esc(c.id)}" ${blocked ? 'disabled' : ''}>
      <b>This is it</b> &mdash; link the thread to ${esc(c.id)}</button>
  </div>`;
}

function linkCard(row){
  const marks = [];
  if (row.marked_created) marks.push('<span class="chip">\u{1FAE1} idea created</span>');
  if (row.marked_shipped) marks.push('<span class="chip">✅ shipped</span>');
  if (row.archived) marks.push('<span class="chip">archived</span>');
  const cands = row.candidates || [];
  // The admin moves an idea between #bugs and #feature-requests by opening a
  // new thread and closing the old one, leaving a link behind. When that link
  // is there the answer is already written down: this thread is not the one to
  // link, and there is nothing to decide beyond dismissing it.
  if (row.superseded_by) {
    return `<div class="lrow moved" data-id="${esc(row.thread_id)}">
      <div class="lhead"><b style="flex:1">${esc(row.title || row.thread_id)}</b>
        <span class="chip">moved</span></div>
      <div class="lmeta">
        <span class="small">Closed, with a link to
          <a href="#" data-act="noop">another thread</a> &mdash; that one carries
          the roadmap link, not this.</span>
      </div>
      ${row.done ? '' : `<div class="lbar">
        <button data-act="dismiss" data-thread="${esc(row.thread_id)}">Dismiss</button>
        <span class="spacer"></span>
        <span class="msg" data-msg="${esc(row.thread_id)}"></span></div>`}
    </div>`;
  }
  return `<div class="lrow${row.done ? ' done' : ''}" data-id="${esc(row.thread_id)}">
    <div class="lhead">
      <b style="flex:1">${esc(row.title || row.thread_id)}</b>
      ${marks.join(' ')}
      ${row.done ? '<span class="chip verdict">linked</span>' : ''}
    </div>
    <div class="lmeta">
      ${row.url ? `<a class="dlink" href="${esc(row.url)}" target="_blank"
                     rel="noopener noreferrer">open the thread</a>` : ''}
      ${row.author ? `<span class="small">reported by <b>${esc(row.author)}</b></span>` : ''}
      <span class="small">${cands.length} candidate${cands.length === 1 ? '' : 's'}</span>
    </div>
    ${row.done ? '' : cands.map(c => linkCandidate(row, c)).join('')}
    ${row.done ? '' : `<div class="lmanual">
      <label class="small">Or link it to an idea the scorer did not suggest
        &mdash; wording can diverge far enough that it never reaches the
        shortlist:</label>
      <div class="lmanualrow">
        <input list="l_ideaids" class="lmanualid" placeholder="idea id"
               data-for="${esc(row.thread_id)}">
        <button data-act="link-manual" data-thread="${esc(row.thread_id)}">Link</button>
      </div>
    </div>`}
    ${row.done ? '' : `<div class="lbar">
      <button data-act="dismiss" data-thread="${esc(row.thread_id)}">
        None of these &mdash; leave it unlinked</button>
      <span class="spacer"></span><span class="msg" data-msg="${esc(row.thread_id)}"></span>
    </div>`}
  </div>`;
}

function renderLinks(){
  const all = (LINKS && LINKS.proposals) || [];
  const shown = all.filter(r =>
    linkFilter === 'all' ? true :
    linkFilter === 'done' ? (r.done || r.verdict) : !(r.done || r.verdict));
  const count = $('#l_count');
  if (count) count.textContent =
    `${all.filter(r => !(r.done || r.verdict)).length} to review, ${all.length} total`;
  const intro = $('#l_intro');
  if (intro) intro.textContent = LINKS && LINKS.generated
    ? `Proposed ${LINKS.generated}${LINKS.model ? ' by ' + LINKS.model : ''}.`
    : 'No proposals yet - run `python -m nwnbot link --upload`.';
  const list = $('#l_list');
  if (list) list.innerHTML = shown.length
    ? shown.map(linkCard).join('')
    : '<p class="small">Nothing here.</p>';
}

function loadLinks(){
  return api('/api/thread-links').then(r => r.json()).then(d => {
    LINKS = d;
    renderLinks();
  });
}

function openLinks(){
  panelHTML(`<h2>Thread links</h2>
    <div id="links">
      <div class="dbar">
        <span id="l_count">loading&hellip;</span>
        <button class="dtab" data-lfilter="open">To review</button>
        <button class="dtab" data-lfilter="done">Done</button>
        <button class="dtab" data-lfilter="all">All</button>
        <span class="spacer"></span>
      </div>
      <p class="intro" id="l_intro">Loading&hellip;</p>
      <div class="dlist" id="l_list"></div>
      <datalist id="l_ideaids"></datalist>
    </div>
    <div class="bar"><span class="spacer"></span><button id="l_close">Close</button></div>`);
  const close = $('#l_close'); if (close) close.onclick = closePanel;
  const dl = $('#l_ideaids');
  if (dl && DATA && DATA.vocab && DATA.vocab.ids)
    dl.innerHTML = DATA.vocab.ids.map(id => `<option value="${esc(id)}">`).join('');
  const root = $('#links'); if (!root) return;
  root.onclick = ev => {
    const tab = ev.target.closest('.dtab');
    if (tab){ linkFilter = tab.dataset.lfilter; return renderLinks(); }
    const btn = ev.target.closest('[data-act]');
    if (!btn || btn.disabled) return;
    if (btn.dataset.act === 'link-manual'){
      const input = root.querySelector(
        `.lmanualid[data-for="${CSS.escape(btn.dataset.thread)}"]`);
      const id = (input && input.value || '').trim();
      if (!id) return;
      return linkAct(btn.dataset.thread, 'link', id);
    }
    linkAct(btn.dataset.thread, btn.dataset.act, btn.dataset.idea || '');
  };
  loadLinks();
}

async function linkAct(threadId, action, ideaId){
  const el = document.querySelector(`#links .lrow[data-id="${CSS.escape(threadId)}"]`);
  const msg = document.querySelector(`#links [data-msg="${CSS.escape(threadId)}"]`);
  if (el) el.classList.add('busy');
  if (msg){ msg.textContent = 'Saving…'; msg.className = 'msg'; }
  try {
    const r = await api('/api/thread-links/action', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({thread_id: threadId, action, idea_id: ideaId})});
    const out = await r.json();
    if (!out.ok){
      if (msg){
        msg.className = 'msg err';
        msg.textContent = (out.errors || [out.message || 'Refused.']).join(' ');
      }
      if (el) el.classList.remove('busy');
      if (out.stale) await loadLinks();
      return;
    }
    // Linking writes `discord` into roadmap.yaml, so the board is stale too.
    await loadLinks();
    await load();
  } catch (e){
    if (msg){ msg.className = 'msg err'; msg.textContent = 'Could not reach the editor: ' + e; }
    if (el) el.classList.remove('busy');
  }
}

// ---- Pending approval -----------------------------------------------------
// Reports nwnbot filed from Discord, waiting for a human answer. They carry
// `triage: true` and are hidden, so nothing here is on the public roadmap yet;
// approving is what puts it there, which is why the route is gated on
// `promote_shipped` rather than `edit`.
//
// No read endpoint: the rows come straight out of DATA.ideas, the way the
// toolset and UAT queues do. Only the three writes go to the server.
// The open lanes, board order, matching STATUS in gen-roadmap.py. Approving is
// the triage decision, so the lane is chosen with it rather than in a second
// visit to the idea form.
const APPROVE_LANES = [
  {id:'confirmed', label:'In progress'},
  {id:'wip',       label:'Up next'},
  {id:'soon',      label:'Soon'},
  {id:'later',     label:'Later'},
  {id:'planned',   label:'Under consideration'},
];

//: How many duplicate suggestions a pending row shows. The scorer stores five;
//: three is what is worth reading before deciding, and a longer list makes the
//: queue harder to work through rather than more accurate.
const APPROVAL_CANDIDATES = 3;

function pendingRows(){
  return (DATA.ideas || []).filter(i => i.triage);
}

function approvalCandidate(iid, c){
  const echo = c.kind === 'echo';
  const score = typeof c.score === 'number' ? c.score.toFixed(2) : '';
  // An `#idea-<id>` anchor: the delegated router turns it into a workspace tab,
  // so a candidate opens BESIDE the queue for comparison instead of navigating
  // away from it. That is the whole reason this is a tab and not a page.
  return `<div class="acand${echo ? ' echo' : ''}">
    <div class="acmeta">
      <a class="id" href="#idea-${esc(c.id)}">${esc(c.id)}</a>
      <span class="score">${esc(score)}</span>
      ${echo ? '<span class="chip echo">already shipped</span>' : ''}
    </div>
    <div class="actitle">${esc(c.title || '')}</div>
    ${echo
      ? `<p class="small">Delivered already, so this is not a duplicate: a report
         that matches shipped work is its own story, most likely a regression.
         Shown for context.</p>`
      : `<button class="pick" data-act="merge" data-id="${esc(iid)}"
           data-dupe="${esc(c.id)}"><b>This one</b> is the duplicate</button>`}
  </div>`;
}

function approvalCard(it){
  const d = it.discord || {};
  const all = it.dupe_candidates || [];
  const cands = all.slice(0, APPROVAL_CANDIDATES);
  const mergeable = cands.filter(c => c.kind !== 'echo').length;
  const hidden = all.length - cands.length;
  return `<div class="pend" data-id="${esc(it.id)}">
    <div class="phead">
      <b style="flex:1">${esc(it.title || it.id)}</b>
      <span class="small">${esc(it.group || '')} &middot; ${esc(it.type || '')}</span>
    </div>
    <div class="pmeta">
      <a class="id" href="#idea-${esc(it.id)}">${esc(it.id)}</a>
      <span class="small">${esc(it.player || 'unmatched reporter')}</span>
      ${d.url ? `<a class="dlink" href="${esc(d.url)}" target="_blank"
                   rel="noopener noreferrer">open the Discord thread</a>` : ''}
    </div>
    <div class="pnotes">${it.notes || '<span class="small">No description.</span>'}</div>
    ${cands.length ? `<div class="acands">
        <div class="small">${mergeable} possible duplicate${mergeable === 1 ? '' : 's'}
          &mdash; open one to compare, or approve as new if none match.${
          hidden > 0 ? ` (${hidden} lower-scoring one${hidden === 1 ? '' : 's'} not shown)` : ''}</div>
        ${cands.map(c => approvalCandidate(it.id, c)).join('')}
      </div>` : '<p class="small">No similar ideas were suggested.</p>'}
    <div class="pbar plabel"><span class="small">Approve as a new idea, into:</span></div>
    <div class="pbar">
      ${APPROVE_LANES.map(l => `<button class="ok" data-act="approve"
         data-id="${esc(it.id)}" data-status="${l.id}">${esc(l.label)}</button>`).join('')}
    </div>
    <div class="pbar">
      <button data-act="reject" data-id="${esc(it.id)}">Reject (unlikely)</button>
      <span class="spacer"></span><span class="msg" data-msg="${esc(it.id)}"></span>
    </div>
  </div>`;
}

function renderApprovals(){
  const rows = pendingRows();
  const count = $('#p_count'); if (count) count.textContent =
    rows.length ? `${rows.length} awaiting approval` : 'nothing awaiting approval';
  const list = $('#p_list'); if (!list) return;
  list.innerHTML = rows.length
    ? rows.map(approvalCard).join('')
    : `<p class="small">Nothing is waiting. Reports arrive here when nwnbot
       files them from #bugs and #feature-requests.</p>`;
}

function openApprovals(){
  panelHTML(`<h2>Pending approval</h2>
    <div id="pending">
      <div class="dbar"><span id="p_count">loading&hellip;</span><span class="spacer"></span></div>
      <p class="intro">Nothing here is on the public roadmap yet. Approving publishes
        it and tells the reporter in their Discord thread; merging credits them on
        the original instead; rejecting marks it unlikely. All three reply in-thread.</p>
      <div class="dlist" id="p_list"></div>
    </div>
    <div class="bar"><span class="spacer"></span><button id="p_close">Close</button></div>`);
  const close = $('#p_close'); if (close) close.onclick = closePanel;
  const root = $('#pending'); if (!root) return;
  // Scoped to the pane, like openDupes: this is one tab among several.
  root.onclick = ev => {
    const btn = ev.target.closest('[data-act]');
    if (btn && !btn.disabled)
      approveAct(btn.dataset.id, btn.dataset.act, btn.dataset.dupe || '',
                 btn.dataset.status || '');
  };
  renderApprovals();
}

async function approveAct(id, action, dupeOf, status){
  const el = document.querySelector(`#pending .pend[data-id="${CSS.escape(id)}"]`);
  const msg = document.querySelector(`#pending [data-msg="${CSS.escape(id)}"]`);
  if (el) el.classList.add('busy');
  if (msg){ msg.textContent = 'Saving…'; msg.className = 'msg'; }
  try {
    const body = {id, action};
    if (action === 'merge') body.dupe_of = dupeOf;
    if (action === 'approve' && status) body.status = status;
    const r = await api('/api/idea-approve', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify(body)});
    const out = await r.json();
    if (!out.ok){
      if (msg){
        msg.className = 'msg err';
        msg.textContent = (out.errors || [out.message || 'Refused.']).join(' ');
      }
      if (el) el.classList.remove('busy');
      if (out.stale) await load();
      return;
    }
    // roadmap.yaml changed underneath: reload before re-rendering, or the row
    // just answered would still be sitting in the queue.
    await load();
    renderApprovals();
  } catch (e){
    if (msg){ msg.className = 'msg err'; msg.textContent = 'Could not reach the editor: ' + e; }
    if (el) el.classList.remove('busy');
  }
}

// ---- Duplicate review -----------------------------------------------------
// Ported in from the standalone /dupes document, which was reachable only by
// typing the URL — nothing in this page linked to it — and whose per-idea
// links (`/#idea-<id>` in a new browser tab) landed on the board, because
// nothing anywhere read that fragment. In here they are plain `#idea-<id>`
// anchors and the delegated router turns them into workspace tabs, which is
// the whole reason this view moved.
//
// The server half is untouched: /api/dupes and /api/dupes/action, both gated
// on `edit`, backed by dupe-suggestions.json beside roadmap.yaml.
let DUPES = null;
let dupeFilter = 'open';

function openDupes(){
  panelHTML(`<h2>Duplicate Review</h2>
    <div id="dupes">
      <div class="dbar">
        <span class="meter"><span class="track"><span class="fill" id="d_fill"></span></span>
          <span id="d_count">loading&hellip;</span></span>
        <button class="dtab" data-dfilter="open">To review</button>
        <button class="dtab" data-dfilter="done">Decided</button>
        <button class="dtab" data-dfilter="all">All</button>
        <span class="spacer"></span>
      </div>
      <p class="intro" id="d_intro">Loading suggestions&hellip;</p>
      <div class="dlist" id="d_list"></div>
    </div>
    <div class="bar"><span class="spacer"></span><button id="d_close">Close</button></div>`);
  const close = $('#d_close'); if (close) close.onclick = closePanel;
  const root = $('#dupes'); if (!root) return;
  // Scoped to the pane, not to the document: the old page could own a global
  // click handler because it WAS the whole page.
  root.onclick = ev => {
    const tab = ev.target.closest('.dtab');
    if (tab){
      dupeFilter = tab.dataset.dfilter;
      return renderDupes();
    }
    const expand = ev.target.closest('[data-act="expand"]');
    if (expand){
      const card = expand.closest('.pair');
      if (card) card.classList.remove('collapsed');
      return;
    }
    const btn = ev.target.closest('[data-verdict]');
    if (btn && !btn.disabled) dupeAct(btn.dataset.id, btn.dataset.verdict);
  };
  loadDupes();
}

function loadDupes(){
  return api('/api/dupes').then(r=>r.json()).then(d=>{
    DUPES = d; renderDupes();
  }).catch(e=>{
    const intro = $('#d_intro'); if (!intro) return;
    intro.innerHTML = `<span style="color:var(--err)">Could not load suggestions: ${esc(String(e))}</span>`;
  });
}

function dupeChips(live){
  if (!live) return '<span class="chip gone">not in roadmap.yaml</span>';
  const out = [];
  if (live.group) out.push(`<span class="chip">${esc(live.group)}</span>`);
  if (live.status) out.push(`<span class="chip">${esc(live.status)}</span>`);
  if (live.type) out.push(`<span class="chip">${esc(live.type)}</span>`);
  if (live.player) out.push(`<span class="chip">${esc(live.player)}</span>`);
  // Merit already paid: setting dupe_of here is consequential, and the server
  // may refuse it outright. Say so before the click, not after.
  if (live.merit_awarded) out.push('<span class="chip merit">merit paid</span>');
  if (live.dupe_of)
    out.push(`<span class="chip merit">already dupe of ${esc(live.dupe_of)}</span>`);
  return out.join(' ');
}

function dupeSide(pr, key){
  const id = pr[key], other = key === 'a' ? pr.b : pr.a;
  const live = (pr.live || {})[key];
  const title = live ? live.title : pr[key + '_title'];
  const blocked = live && live.dupe_of;
  return `<div class="side">
    <h3>${esc(title)}</h3>
    <div class="dmeta"><a class="id" href="#idea-${esc(id)}">${esc(id)}</a>
      ${dupeChips(live)}</div>
    <div class="just">${esc(pr[key + '_just'] || '')}</div>
    <button class="pick" data-id="${esc(pr.id)}" data-verdict="${key}"
      ${live && !pr.already && !blocked ? '' : 'disabled'}
      title="${blocked ? 'Already a duplicate of ' + esc(live.dupe_of) + ' — clear that in the editor first' : ''}">
      <b>This one</b> is the duplicate &mdash; point it at ${esc(other)}</button>
  </div>`;
}

function dupeCard(pr){
  const v = pr.verdict;
  const cls = pr.already || v === 'a' || v === 'b' ? 'done'
            : v === 'no' ? 'no' : v === 'unsure' ? 'skip' : '';
  const collapsed = (v || pr.already) ? ' collapsed' : '';
  let verdictChip = '';
  if (pr.already) verdictChip = '<span class="chip verdict">merged</span>';
  else if (v === 'a' || v === 'b')
    verdictChip = `<span class="chip verdict">${esc(pr[v])} &rarr; ${esc(v === 'a' ? pr.b : pr.a)}</span>`;
  else if (v === 'no') verdictChip = '<span class="chip">not a duplicate</span>';
  else if (v === 'unsure') verdictChip = '<span class="chip">skipped</span>';

  return `<div class="pair ${cls}${collapsed}" data-id="${esc(pr.id)}">
    <div class="head">
      <strong style="font-size:13px">${esc(pr.a_title)}</strong>
      <span class="id">vs</span>
      <strong style="font-size:13px">${esc(pr.b_title)}</strong>
      ${pr.both_ways ? '<span class="chip mutual" title="Both items independently named the other">mutual</span>' : ''}
      <span class="chip">score ${Number(pr.score).toFixed(2)}</span>
      ${verdictChip}
      <span class="spacer"></span>
      ${(v || pr.already) ? `<button data-act="expand" data-id="${esc(pr.id)}">change</button>` : ''}
    </div>
    <div class="dbody">${dupeSide(pr, 'a')}${dupeSide(pr, 'b')}</div>
    <div class="why"><b>Why the model paired them:</b> ${esc(pr.why)}
      ${pr.why2 ? '<br><b>And from the other side:</b> ' + esc(pr.why2) : ''}</div>
    <div class="acts">
      <button data-id="${esc(pr.id)}" data-verdict="no">Not a duplicate</button>
      <button data-id="${esc(pr.id)}" data-verdict="unsure">Skip for now</button>
      <span class="msg" data-msg="${esc(pr.id)}"></span>
    </div>
  </div>`;
}

function renderDupes(){
  if (!DUPES || !$('#d_list')) return;
  const all = DUPES.pairs || [];
  const open = all.filter(pr => !pr.verdict && !pr.already);
  const done = all.filter(pr => pr.verdict || pr.already);
  const shown = dupeFilter === 'open' ? open : dupeFilter === 'done' ? done : all;
  const pct = all.length ? Math.round(done.length / all.length * 100) : 0;
  $('#d_fill').style.width = pct + '%';
  $('#d_count').textContent = `${done.length} of ${all.length} decided`;
  document.querySelectorAll('#dupes .dtab').forEach(t=>
    t.classList.toggle('on', t.dataset.dfilter === dupeFilter));
  const merged = all.filter(pr => pr.already || pr.verdict === 'a' || pr.verdict === 'b').length;
  const rejected = all.filter(pr => pr.verdict === 'no').length;
  $('#d_intro').innerHTML =
    DUPES.missing
      ? 'No <code>dupe-suggestions.json</code> in the repo, so there is nothing to review.'
    : DUPES.error ? `<span style="color:var(--err)">${esc(DUPES.error)}</span>`
    : `<strong>${all.length} candidate pairs</strong> proposed by ${esc(DUPES.model)}. `
      + `Approving one sets <code>dupe_of</code> on the item you pick, exactly as the `
      + `editor would &mdash; nothing else is touched, and the duplicate keeps its own `
      + `<code>player</code> and its merit. <strong>${merged}</strong> merged so far, `
      + `<strong>${rejected}</strong> rejected. Rejections are recorded too: that is the `
      + `half of the record roadmap.yaml cannot hold.`;
  $('#d_list').innerHTML = shown.length
    ? shown.map(dupeCard).join('')
    : `<p class="empty">${dupeFilter === 'open' ? 'Nothing left to review.' : 'Nothing here yet.'}</p>`;
}

async function dupeAct(id, verdict){
  const el = document.querySelector(`#dupes .pair[data-id="${CSS.escape(id)}"]`);
  const msg = document.querySelector(`#dupes [data-msg="${CSS.escape(id)}"]`);
  if (el) el.classList.add('busy');
  if (msg){ msg.textContent = 'Saving…'; msg.className = 'msg'; }
  try {
    const r = await api('/api/dupes/action', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({id, verdict})});
    const out = await r.json();
    if (!out.ok){
      if (msg){
        msg.className = 'msg err';
        msg.textContent = (out.errors || [out.message || 'Refused.']).join(' ');
      }
      if (el) el.classList.remove('busy');
      return;
    }
    // Approving writes dupe_of into roadmap.yaml, so the backlog this page is
    // holding is now stale — reload it as well as the suggestions.
    await loadDupes();
    await load();
  } catch (e){
    if (msg){ msg.className = 'msg err'; msg.textContent = 'Could not reach the editor: ' + e; }
    if (el) el.classList.remove('busy');
  }
}

function modalHTML(html){ $('#modalbox').innerHTML=html; $('#modal').classList.add('show'); }
function closeModal(){ $('#modal').classList.remove('show'); }
$('#modal').onclick = e=>{ if(e.target.id==='modal') closeModal(); };

// Palette Finder: search where a blueprint lives in the toolset palette.
let pfTimer=null;
// ---- LLM change review -----------------------------------------------
// Everything a model wrote into this repo, worst-first. Ordering comes from the
// priority score each task recipe computed at generation time; nothing here
// re-asks a model anything.
let LC = {showDone:false, task:'', data:null, mode:'batch'};

function lcRowHTML(row){
  const warn = row.warnings.length
    ? `<div class="lc-warn">! ${row.warnings.map(esc).join(' · ')}</div>` : '';
  const before = (row.before===null || row.before===undefined || row.before==='')
    ? '<span class="lc-before">(was empty)</span>'
    : `<div class="lc-before">${esc(String(row.before))}</div>`;
  const done = row.review!=='pending';
  const rr = row.item
    ? `<button class="rr" data-act="reroll" data-engine="gemma" data-id="${row.id}">↻ Gemma</button>
       <button class="rr" data-act="reroll" data-engine="sonnet" data-id="${row.id}">↻ Sonnet</button>`
    : '';
  const acts = done
    ? `<span class="small">${esc(row.review)}</span>
       <button data-act="revert" data-id="${row.id}">Revert</button>${rr}`
    : `<button data-act="approve" data-id="${row.id}">Approve</button>
       <button data-act="edit" data-id="${row.id}">Edit</button>
       <button data-act="revert" data-id="${row.id}">Revert</button>${rr}`;
  // Which model wrote this. A batch is mostly Gemma with the odd Sonnet
  // recovery in it, so the source belongs on the ROW -- the group header can
  // only name one and would misreport every fallback in the batch.
  const src = row.source||'';
  const srcCls = src.indexOf('sonnet')===0 ? 'lc-src sonnet' : 'lc-src';
  return `<div class="lc-row ${done?'lc-done':''}">
    <div class="lc-file">${esc(row.file)} <span class="small">${esc(row.field)}</span>
      ${src?`<span class="${srcCls}">· ${esc(src)}</span>`:''}
      ${row.priority?`<span class="small">· p=${row.priority}</span>`:''}
      ${row.confidence!=null?`<span class="small">· conf ${row.confidence}</span>`:''}</div>
    ${before}
    <div class="lc-after">${esc(String(row.after??''))}</div>
    ${warn}
    <div class="lc-acts">${acts}</div>
  </div>`;
}

// ---- compare view: one item, its stats, both halves of its description ----
// Reviewing prose about an object without seeing the object is guesswork, so
// every row carries the item's real property list with each value's standing
// among all items of its kind in this module.
function lcPropsHTML(item){
  if(!item) return '<div class="small">no item stats available</div>';
  const rows = (item.properties||[]).map(p=>{
    const i = p.indexOf(' -- ');
    if(i<0) return `<li>${esc(p)}</li>`;
    const rank = p.slice(i+4);
    const cls = /nothing in the world|very greatest/.test(rank) ? 'rank-top' : 'rankw';
    return `<li>${esc(p.slice(0,i))} <span class="${cls}">${esc(rank)}</span></li>`;
  }).join('');
  const link = item.wiki_url
    ? ` &middot; <a href="${esc(item.wiki_url)}" target="_blank">wiki</a>` : '';
  return `<div class="lc-props">
    <div class="small"><b>${esc(item.base_item||'')}</b> &middot;
      tier <b>${esc(item.overall_tier||'')}</b> &middot;
      value ${esc(item.gold_tier||'')}${link}</div>
    <ul style="margin:6px 0 0;padding:0">${rows||'<li class="lc-empty">no properties</li>'}</ul>
    ${(item.sources||[]).length?`<div class="small" style="margin-top:6px">${esc(item.sources[0])}</div>`:''}
  </div>`;
}

function lcHalfHTML(half, label){
  if(!half) return `<div class="lc-half"><div class="lbl">${label}</div>
    <div class="lc-empty">not written yet</div></div>`;
  const src = half.source||'';
  const srcCls = src.indexOf('sonnet')===0 ? 'lc-src sonnet' : 'lc-src';
  const warn = half.warnings.length
    ? `<div class="lc-warn">! ${half.warnings.map(esc).join(' · ')}</div>` : '';
  const acts = half.id
    ? `<div class="lc-acts">
         ${half.review==='pending'?`<button data-act="approve" data-id="${half.id}">Approve</button>`:''}
         <button data-act="edit" data-id="${half.id}">Edit</button>
         <button data-act="revert" data-id="${half.id}">Revert</button>
         <button class="rr" data-act="reroll" data-engine="gemma"
                 data-id="${half.id}" title="Generate a fresh one on the local Gemma box">↻ Gemma</button>
         <button class="rr" data-act="reroll" data-engine="sonnet"
                 data-id="${half.id}" title="Generate a fresh one with Claude Sonnet (uses your Claude subscription)">↻ Sonnet</button>
       </div>`
    : `<div class="lc-acts">
         <span class="small">no ledger record — edited outside the panel</span>
         <button data-act="adopt" data-file="${esc(half.file||'')}"
                 data-field="${esc(half.field)}"
                 title="Record this text as-is so it can be approved and tracked">Keep this</button>
         <button class="rr" data-act="reroll-field" data-engine="gemma"
                 data-file="${esc(half.file||'')}" data-field="${esc(half.field)}">↻ Gemma</button>
         <button class="rr" data-act="reroll-field" data-engine="sonnet"
                 data-file="${esc(half.file||'')}" data-field="${esc(half.field)}">↻ Sonnet</button>
       </div>`;
  return `<div class="lc-half filled">
    <div class="lbl">${label}
      <span class="${srcCls}">${esc(src)}</span>
      ${half.review!=='pending'?`<span class="small">· ${esc(half.review)}</span>`:''}</div>
    <div class="txt">${esc(half.text)}</div>
    ${warn}${acts}
  </div>`;
}

function lcCompareHTML(rows){
  return rows.map(r=>{
    const name = (r.item && r.item.name) || r.file.split('/').pop();
    return `<div class="lc-item">
      <h3>${esc(name)} <span class="small">${esc(r.file)}</span></h3>
      <div class="lc-body">
        ${lcPropsHTML(r.item)}
        <div class="lc-halves">
          ${lcHalfHTML(r.unidentified,'Unidentified — before the player identifies it')}
          ${lcHalfHTML(r.identified,'Identified — what they read after')}
        </div>
      </div>
    </div>`;
  }).join('');
}

function lcRender(){
  const box=$('#lc_results'), meta=$('#lc_meta');
  if(!box) return;
  const d=LC.data;
  if(!d){ box.innerHTML='<p class="small">Loading…</p>'; return; }
  if(d.unavailable){
    meta.textContent='';
    box.innerHTML='<p class="small">The <code>bin/llm</code> harness is not installed '+
      'on this checkout, so there is nothing to review.</p>'; return;
  }
  meta.textContent = d.pending+' pending of '+d.total+' recorded'+
    (d.truncated?' (showing the first '+d.shown+')':'');
  if(d.mode==='compare'){
    box.innerHTML = d.rows.length
      ? lcCompareHTML(d.rows)
      : '<p class="small">Nothing to compare.</p>';
    return;
  }
  if(!d.groups.length){
    box.innerHTML='<p class="small">Nothing to review. '+
      (d.total?'Tick "show reviewed" to see what has already been handled.'
             :'Run a task with <code>python3 bin/llm/run.py &lt;task&gt; --apply</code> first.')+
      '</p>'; return;
  }
  box.innerHTML = d.groups.map(g=>{
    const ids = g.rows.filter(r=>r.review==='pending').map(r=>r.id);
    const bulk = ids.length
      ? `<button data-act="approve_group" data-ids="${ids.join(',')}">Approve all ${ids.length}</button>`
      : '';
    return `<div class="lc-group lc-risk-${esc(g.risk)}">
      <h3>${esc(g.task)} · ${esc(g.risk)} · ${g.count} change${g.count===1?'':'s'}
        ${g.flagged?`<span class="lc-warn">(${g.flagged} flagged)</span>`:''}</h3>
      <div class="small">${esc(g.batch)} · ${esc(g.sources||g.source||'')} · ${esc(g.ts||'')}</div>
      <div class="lc-acts">${bulk}</div>
      ${g.rows.map(lcRowHTML).join('')}
    </div>`;
  }).join('');
}

async function lcLoad(){
  const qs='/api/changes?done='+(LC.showDone?'1':'0')+'&task='+encodeURIComponent(LC.task)
    +'&mode='+LC.mode;
  const r=await fetch(qs);
  LC.data=await r.json();
  lcRender();
}

async function lcAct(body){
  body.show_done=LC.showDone; body.task=LC.task; body.mode=LC.mode;
  const r=await api('/api/changes/action',
    {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const res=await r.json();
  banner(res.ok?'ok':'bad', res.message||'');
  if(res.ok){ LC.data=res; lcRender(); }
}

function openChanges(){
  panelHTML(`<h2>LLM Changes</h2>
    <p class="small">Every field a model wrote into <code>unpacked/</code>, recorded in
      <code>llm-changes/*.jsonl</code>. Sorted worst-first by the priority the task
      recipe computed — validator warnings, near-duplicate score and the model's own
      confidence. <b>Revert</b> restores the previous value on disk; <b>Edit</b> replaces
      it with your own text. Both are recorded, so nothing is lost either way.</p>
    <div class="lc-bar">
      <select id="lc_mode">
        <option value="batch">by batch</option>
        <option value="compare">by item (both descriptions + stats)</option>
      </select>
      <select id="lc_task"><option value="">all tasks</option></select>
      <label class="small"><input type="checkbox" id="lc_done"> show reviewed</label>
      <span class="pf-meta" id="lc_meta"></span>
    </div>
    <div id="lc_results"></div>
    <div class="bar"><span class="spacer"></span><button id="lc_close">Close</button></div>`);
  $('#lc_close').onclick=closePanel;
  $('#lc_done').checked=LC.showDone;
  $('#lc_done').onchange=e=>{ LC.showDone=e.target.checked; lcLoad(); };
  $('#lc_task').onchange=e=>{ LC.task=e.target.value; lcLoad(); };
  $('#lc_mode').value=LC.mode;
  $('#lc_mode').onchange=e=>{
    LC.mode=e.target.value;
    $('#lc_task').disabled = (LC.mode==='compare');   // compare spans tasks
    lcLoad();
  };
  $('#lc_task').disabled = (LC.mode==='compare');
  // Delegated so the handlers survive every re-render.
  $('#lc_results').addEventListener('click', async e=>{
    const b=e.target.closest('button[data-act]'); if(!b) return;
    const act=b.dataset.act;
    if(act==='approve_group'){
      const ids=b.dataset.ids.split(',');
      if(!confirm('Approve all '+ids.length+' changes in this group?')) return;
      return lcAct({action:'approve_group', ids});
    }
    if(act==='revert'){
      if(!confirm('Restore the previous value on disk?')) return;
      return lcAct({action:'revert', id:b.dataset.id});
    }
    if(act==='adopt'){
      return lcAct({action:'adopt', file:b.dataset.file, field:b.dataset.field});
    }
    if(act==='reroll'||act==='reroll-field'){
      // A roll takes ~5-20s on Gemma. Disable the row's buttons and say so,
      // or an impatient second click queues a second generation.
      const engine=b.dataset.engine;
      const row=b.closest('.lc-acts');
      const olds=[...row.querySelectorAll('button')].map(x=>[x,x.textContent]);
      olds.forEach(([x])=>x.disabled=true);
      b.textContent='rolling…';
      try {
        await lcAct(b.dataset.id
          ? {action:'reroll', id:b.dataset.id, engine}
          : {action:'reroll', file:b.dataset.file, field:b.dataset.field, engine});
      } finally {
        olds.forEach(([x,txt])=>{ x.disabled=false; x.textContent=txt; });
      }
      return;
    }
    if(act==='edit'){
      const row=b.closest('.lc-row');
      const cur=row.querySelector('.lc-after').textContent;
      const text=prompt('Replace the generated text with:', cur);
      if(text===null) return;
      return lcAct({action:'edit', id:b.dataset.id, text});
    }
    return lcAct({action:act, id:b.dataset.id});
  });
  lcLoad().then(()=>{
    const sel=$('#lc_task');
    if(sel && LC.data && LC.data.tasks){
      LC.data.tasks.forEach(t=>{
        const o=document.createElement('option'); o.value=t; o.textContent=t;
        sel.appendChild(o);
      });
      sel.value=LC.task;
    }
  });
}

// --- Release notes -------------------------------------------------------
// The same generator the command line uses (bin/gen-release-notes.py), so the
// notes a tester reads here are byte-identical to the ones published later.
// The audience decides the ENDPOINT, not a parameter: the admin audience is a
// different document (hidden items, unclaimed commits) behind its own cap.
const RN_TITLES = {
  testers: ['Release notes · Testers',
            'What has landed on the test realm since the last promotion to the live '
            + 'season, and which checks still need someone to run them.'],
  players: ['Release notes · Players',
            'The same changes as a Discord post: one line per change, linked to '
            + 'its forum thread. Copy it and paste it into the announcements '
            + 'channel when the diff is promoted to the live season.'],
  admin:   ['Release notes · Admin',
            'Everything in the other two, plus hidden items, open publish/toolset '
            + 'steps, and the commits no roadmap item claimed.'],
};

function rnUrl(audience, extra){
  const base = audience==='admin' ? '/api/release-notes/admin'
                                  : '/api/release-notes?audience='+encodeURIComponent(audience);
  if (!extra) return base;
  return base + (base.includes('?') ? '&' : '?') + extra;
}

async function openReleaseNotes(audience){
  const [title, blurb] = RN_TITLES[audience] || RN_TITLES.testers;
  panelHTML(`<h2>${esc(title)}</h2>
    <p class="small">${esc(blurb)}</p>
    <div class="rn-bar">
      <button id="rn_copy">Copy</button>
      <select id="rn_model" title="Which model on the LAN LLM box does the rewrite"></select>
      <button id="rn_flavor" title="${audience==='players'
        ? `Pick up to three emojis for each change. Runs on the LAN LLM box; the
first run takes a while, after which it is cached. An item the model skips keeps
the one emoji its type gets.`
        : `Rewrite each note in plain language and merge
related items into one bullet. Runs on the LAN LLM box; the first run takes a
while, after which it is cached.`}">${audience==='players'
        ? 'Pick emojis with local model' : 'Rewrite with local model'}</button>
      <span class="spacer"></span>
      <span class="small" id="rn_meta"></span>
    </div>
    <p class="small" id="rn_model_hint"></p>
    <pre id="rn_out">Loading…</pre>
    <div class="bar"><span class="spacer"></span><button id="rn_close">Close</button></div>`);
  $('#rn_close').onclick=()=>{ closePanel(); };
  $('#rn_copy').onclick=()=>{
    navigator.clipboard.writeText($('#rn_out').textContent||'')
      .then(()=>banner('ok','Release notes copied to the clipboard.'),
            ()=>banner('bad','Could not copy — select the text and copy manually.'));
  };
  rnModels();
  $('#rn_flavor').onclick=()=>rnLoad(audience, true);
  rnLoad(audience, false);
}

async function rnModels(){
  const sel=$('#rn_model');
  if (!sel) return;
  const render=(models)=>{
    // Every model the box serves is offered by name, with what it is good for
    // as the option's tooltip. Nothing is filtered on whether the box answered:
    // it only loads a model when a request asks for one, so "unloaded" is its
    // resting state and an empty dropdown would make the button look broken.
    sel.innerHTML=models.filter(m=>m.source!=='error')
      .map(m=>`<option value="${esc(m.name)}" title="${esc(m.hint||'')}">${
        esc(m.label||m.name)}${m.source==='extra'?' (not in config.py)':''
        }</option>`).join('');
    RN_MODELS={}; models.forEach(m=>{ RN_MODELS[m.name]=m; });
    rnModelHint();
  };
  try{
    const r=await api('/api/release-notes/models');
    const res=await r.json();
    render(res.models||[]);
    const err=(res.models||[]).find(m=>m.source==='error');
    // The box being unreachable is not fatal here -- the rewrite is opt-in and
    // falls back to the deterministic notes -- but it is why a run will fail.
    if (err) sel.title=err.name;
    sel.onchange=rnModelHint;
  }catch(e){ render([{name:'default', label:'default'}]); }
}

// Which model is selected, spelled out under the bar: the dropdown shows one
// line and these differ by an order of magnitude in speed.
let RN_MODELS={};
function rnModelHint(){
  const sel=$('#rn_model'), note=$('#rn_model_hint');
  if (!sel || !note) return;
  const m=RN_MODELS[sel.value]||{};
  note.textContent=m.hint||'';
}

async function rnLoad(audience, flavor){
  const out=$('#rn_out'), meta=$('#rn_meta'), btn=$('#rn_flavor');
  if (!out) return;
  const model=($('#rn_model')&&$('#rn_model').value)||'default';
  const label=btn?btn.textContent:'';
  if (flavor && btn){ btn.disabled=true; btn.textContent='Rewriting… (up to a few minutes)'; }
  out.textContent = flavor ? 'Asking the local model to rewrite these notes…' : 'Loading…';
  meta.textContent='';
  try{
    const r=await api(rnUrl(audience, flavor
      ? 'flavor=1&model='+encodeURIComponent(model) : ''));
    const res=await r.json();
    if (!res.ok && !res.markdown){
      out.textContent=(res.errors||['the generator failed']).join('\n');
      if (res.warnings) out.textContent+='\n\n'+res.warnings;
      return;
    }
    out.textContent=res.markdown||'(no output)';
    const bits=[];
    if (res.flavored) bits.push((audience==='players' ? 'emoji by '
                                                     : 'rewritten by ')+model);
    if (DATA.environments && DATA.environments.base)
      bits.push('since '+DATA.environments.base);
    meta.textContent=bits.join(' · ');
    // The generator warns on stderr about anything it had to repair or fall
    // back on -- surfacing it is the difference between "the model merged two
    // items" and "the model silently dropped one".
    if (res.warnings) banner('warn', res.warnings);
  }catch(e){
    out.textContent='Request failed: '+e;
  }finally{
    if (flavor && btn){ btn.disabled=false; btn.textContent=label; }
  }
}

function openPalette(){
  panelHTML(`<h2>Palette Finder</h2>
    <p class="small">Search a creature/item/placeable by name (or resref) and see
      where it lives in the in-game toolset palette. The map is built by
      <code>bin/gen-palette-map.py</code> — a standalone script, not the wiki
      build. Click <b>Refresh</b> after adding or moving blueprints.</p>
    <div class="pf-bar">
      <input id="pf_q" placeholder="search name or resref…" autocomplete="off">
      <button id="pf_refresh">Refresh palette map</button>
    </div>
    <div class="pf-bar" style="margin-top:0;">
      <span class="pf-meta" id="pf_meta"></span>
    </div>
    <div id="pf_results"></div>
    <div class="bar"><span class="spacer"></span><button id="pf_close">Close</button></div>`);
  $('#pf_close').onclick=closePanel;
  const q=$('#pf_q');
  q.oninput=()=>{ clearTimeout(pfTimer); pfTimer=setTimeout(pfSearch, 180); };
  $('#pf_refresh').onclick=async()=>{
    const b=$('#pf_refresh'); b.disabled=true; const old=b.textContent;
    b.textContent='Refreshing…';
    try{
      const r=await api('/api/palette/refresh',
        {method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
      const res=await r.json();
      banner(res.ok?'ok':'bad', (res.message||'') + (res.output?'\n\n'+res.output:''));
      pfSearch();
    } finally { b.disabled=false; b.textContent=old; }
  };
  q.focus();
  pfSearch();
}
async function pfSearch(){
  const term=$('#pf_q') ? $('#pf_q').value.trim() : '';
  const r=await api('/api/palette?q='+encodeURIComponent(term));
  const d=await r.json();
  const meta=$('#pf_meta'), box=$('#pf_results');
  if(!meta||!box) return;
  if(!d.built){
    meta.textContent='Palette map not built yet — click "Refresh palette map".';
    box.innerHTML=''; return;
  }
  meta.textContent = (term
      ? d.matched+' match'+(d.matched===1?'':'es')+' of '+d.total
      : d.total+' blueprints indexed')
    + ' · built '+ (d.built||'').replace('T',' ');
  if(!term){ box.innerHTML='<p class="small">Type to search…</p>'; return; }
  if(!d.results.length){ box.innerHTML='<p class="small">No matches.</p>'; return; }
  box.innerHTML='<table><thead><tr><th>Name</th><th>Type</th>'
    +'<th>Palette location</th><th>Section</th><th>ResRef</th></tr></thead><tbody>'
    + d.results.map(e=>{
        const sect = e.in_palette===false ? ''
          : (e.custom_palette ? '<span class="pf-custom">Custom</span>'
                              : '<span class="pf-std">Standard</span>');
        return '<tr><td>'+esc(e.name)+'</td>'
          +'<td class="pf-type">'+esc(e.type)+'</td>'
          +'<td class="'+(e.in_palette===false?'pf-orphan':'pf-path')+'">'
            +esc(e.palette||'—')+'</td>'
          +'<td>'+sect+'</td>'
          +'<td class="pf-rr">'+esc(e.resref)+'</td></tr>';
      }).join('')
    + '</tbody></table>';
}

// ---- work queues: Toolset Queue / UAT Queue -------------------------------
// The hand-off panel shows one idea's steps. These show one KIND of step across
// the whole backlog, which is what you actually want when you are sitting in
// the toolset (place these waypoints, tune these portraits) or in the game
// client (run these checks, and on what character). Rows are read straight from
// DATA.ideas — no new read endpoint — and each control writes just its own step
// through /api/step-status.
const STEP_KINDS = ['toolset','uat','admin'];
let QUEUE = {kind:'toolset', filter:'', showDone:false, showDeployed:false,
             mine:false};

// Every step of the wanted kinds, flattened, with its owning idea.
function queueRows(kinds){
  const out=[];
  DATA.ideas.forEach(it=>{
    if (it.hidden) return;
    // Deployed ideas are finished business; their leftover steps would
    // otherwise sit in the queue forever. `implemented`/`manual` still show —
    // those are the shipped-but-in-testing items the UAT queue exists for.
    if (!QUEUE.showDeployed && it.status==='deployed') return;
    (it.manual_steps||[]).forEach((s,i)=>{
      if (!s || typeof s!=='object') return;
      const k = STEP_KINDS.indexOf(s.kind)>=0 ? s.kind : 'admin';
      if (kinds.indexOf(k)<0) return;
      if (!QUEUE.showDone && s.status==='done') return;
      // "Only mine" is what turns this from a backlog into a worklist for a
      // tester who has claimed a handful of checks.
      if (QUEUE.mine && !isMine(s.claimed_by||'')) return;
      out.push({idea:it, step:s, index:i, kind:k});
    });
  });
  // Blockers first, then failed (needs another code change) before unstarted
  // before in-progress, then by idea title.
  const rank = s => s.status==='done' ? 3
    : (s.status==='failed' ? 0 : (s.status==='wip' ? 1 : 2));
  out.sort((a,b)=> (b.step.blocker?1:0)-(a.step.blocker?1:0)
                || rank(a.step)-rank(b.step)
                || String(a.idea.title||'').localeCompare(String(b.idea.title||'')));
  return out;
}

function testerKey(s){ return (s.tester||'').trim(); }

// Distinct tester values already in use — the datalist that keeps "wizard 43+"
// from becoming four spellings of the same requirement.
function knownTesters(){
  const seen=new Map();
  DATA.ideas.forEach(it=>(it.manual_steps||[]).forEach(s=>{
    const t = s && typeof s==='object' ? testerKey(s) : '';
    if (t && !seen.has(t.toLowerCase())) seen.set(t.toLowerCase(), t);
  }));
  return [...seen.values()].sort((a,b)=>a.localeCompare(b));
}

function queueRowHTML(r, withTester){
  const s=r.step, g=(DATA.vocab.groups.find(x=>x.id===r.idea.group)||{}).title||r.idea.group||'';
  const sel = v => `<select class="q_status" data-id="${esc(r.idea.id)}" data-i="${r.index}">`
    + STEP_ORDER.map(o=>`<option value="${o}"${v===o?' selected':''}>`
        + QSTEP_LABEL[o] + '</option>').join('')
    + '</select>';
  const kindSel = `<select class="q_kind" data-id="${esc(r.idea.id)}" data-i="${r.index}">`
    + STEP_KINDS.map(k=>`<option value="${k}"${r.kind===k?' selected':''}>${k}</option>`).join('')
    + '</select>';
  const tester = withTester
    ? `<input class="tester q_tester" list="q_testers" placeholder="who can test?"
              value="${esc(testerKey(s))}" data-id="${esc(r.idea.id)}" data-i="${r.index}">`
    : '';
  // The status/kind/tester controls all write through /api/step-status, which
  // needs `edit`. A tester gets the claim + result pair instead: same row, a
  // different (and much narrower) endpoint behind it.
  const admin = CAN('edit') ? `${tester}${kindSel}${sel(s.status||'open')}` : '';
  const held = (s.claimed_by||'').trim();
  const stamp = (s.tested_by||'').trim()
    ? `<span class="qsub">reported by ${esc(s.tested_by)}${
         s.tested_on?' · '+esc(s.tested_on):''}</span>` : '';
  let mineBits = '';
  if (withTester && CAN('uat')){
    const claimBtn = !held
      ? `<button class="q_claim" data-id="${esc(r.idea.id)}" data-i="${r.index}"
                 >Claim</button>`
      : ((isMine(held) || CAN('edit'))
          ? `<button class="q_release" data-id="${esc(r.idea.id)}" data-i="${r.index}"
                     >Release</button>` : '');
    mineBits = `
      <div class="qctl qclaim">
        ${held?`<span class="ho-chip${isMine(held)?' me':''}">claimed by ${esc(held)}</span>`
              :'<span class="qsub">unclaimed</span>'}
        ${claimBtn}
        <button class="q_open" data-goto="${esc(r.idea.id)}"
                title="Open the item to write up what you found">Report…</button>
        ${stamp}
      </div>`;
  }
  return `<div class="qrow${s.status==='done'?' done':(s.status==='failed'?' failed':'')}">
    <div class="qmeta">
      <button class="qtitle" data-goto="${esc(r.idea.id)}">${esc(r.idea.title||r.idea.id)}</button>
      <span class="qsub">${esc(dispAmp(g))}${s.blocker?' · <span class="qblock">BLOCKER</span>':''}${s.status==='failed'?' · <span class="qfail">FAILED</span>':''}</span>
    </div>
    <div class="qtext">${esc(s.step||'')}</div>
    ${admin?`<div class="qctl">${admin}</div>`:''}
    ${mineBits}
    ${(s.result||'').trim()?`<div class="qtext qresult">${esc(s.result)}</div>`:''}
  </div>`;
}

// Plain-text version of what is on screen — for pasting into a toolset session
// or a notes file, where a browser tab is not welcome.
function queueChecklist(groups){
  return groups.map(([label, rows]) => label + '\n'
    + rows.map(r=>'  [ ] ' + (r.step.blocker?'(BLOCKER) ':'')
        + (r.step.status==='failed'?'(FAILED) ':'')
        + (testerKey(r.step)?'('+testerKey(r.step)+') ':'')
        + (r.idea.title||r.idea.id) + ' — '
        + String(r.step.step||'').replace(/\s+/g,' ')).join('\n')
  ).join('\n\n');
}

function renderQueue(){
  const box=$('#qresults'); if(!box) return;
  const uat = QUEUE.kind==='uat';
  const rows = queueRows(uat ? ['uat'] : ['toolset'])
    .filter(r=>{
      const f=QUEUE.filter.toLowerCase(); if(!f) return true;
      return (r.step.step||'').toLowerCase().includes(f)
          || (r.idea.title||'').toLowerCase().includes(f)
          || testerKey(r.step).toLowerCase().includes(f);
    });
  // UAT groups by who can run the check; toolset groups by toolset vs deploy.
  const buckets=new Map();
  rows.forEach(r=>{
    const key = uat ? (testerKey(r.step) || 'Any / unspecified') : 'Toolset';
    if(!buckets.has(key)) buckets.set(key, []);
    buckets.get(key).push(r);
  });
  const order=[...buckets.entries()].sort((a,b)=>{
    // "Any / unspecified" last: it is the triage pile, not the work.
    const la=a[0]==='Any / unspecified', lb=b[0]==='Any / unspecified';
    return (la?1:0)-(lb?1:0) || a[0].localeCompare(b[0]);
  });
  $('#q_count').textContent = rows.length + (rows.length===1?' step':' steps')
    + (QUEUE.showDone?' (including done)':' outstanding')
    + (QUEUE.showDeployed?'':' · deployed ideas hidden');
  box.innerHTML = order.length
    ? order.map(([label,rs])=>`<div class="qgroup">${esc(label)}
        <span class="n">${rs.length}</span></div>`
        + rs.map(r=>queueRowHTML(r, uat)).join('')).join('')
    : '<p class="small">Nothing here. '
      + (QUEUE.filter?'No step matches that filter.':'Queue is clear.') + '</p>';
  box.dataset.plain = queueChecklist(order);
}

async function stepWrite(id, index, patch){
  const it = DATA.ideas.find(x=>x.id===id);
  const s = it && (it.manual_steps||[])[index];
  if (!s) return;
  const body = Object.assign({id, index, step: s.step}, patch);
  const r = await api('/api/step-status',
    {method:'POST', headers:{'Content-Type':'application/json'},
     body: JSON.stringify(body)});
  const res = await r.json();
  if (!res.ok){
    banner('bad', res.message || (res.errors||[]).join('\n') || 'Step update failed.');
    return;
  }
  Object.assign(s, patch);           // keep the in-memory copy in step
  baseVersion = res.version || baseVersion;
  // Rebase the per-idea merge baseline too. Rebasing baseVersion alone is what
  // made these ticks vanish: with the versions equal, /api/save skips the
  // three-way merge and writes the page's document wholesale — including the
  // hand-off panel's HO, a snapshot of this idea's steps taken back when the
  // form was opened, which still says every step is open.
  if (res.hashes && baseHashes) Object.assign(baseHashes, res.hashes);
  // …and the open form's working copy has to take the same write, or the very
  // next Save undoes it. Merged field-by-field rather than rebuilt: the panel
  // may hold unsaved edits, and this queue is usually driven with a form open
  // behind it.
  mergeServerIdea(it, STEP_SERVER_FIELDS.concat(Object.keys(patch)));
  renderQueue();
}

// Claim/release from the queue. Deliberately not stepWrite(): that posts to
// /api/step-status, which needs `edit`. This is the tester's own endpoint, and
// it is the reason the queue is usable by a role that cannot save.
async function queueClaim(id, index, release){
  const it = DATA.ideas.find(x=>x.id===id);
  const s = it && (it.manual_steps||[])[index];
  if (!s) return;
  try {
    const r = await api('/api/uat-claim',
      {method:'POST', headers:{'Content-Type':'application/json'},
       body: JSON.stringify({id, index, step:s.step, release: !!release})});
    const res = await r.json();
    if (!res.ok){
      banner('bad', res.message || (res.errors||[]).join('\n') || 'Claim failed.');
      return;
    }
    // The server may have moved the status as well as the claim, so take its
    // copy of the idea rather than patching two fields and hoping.
    if (res.idea) Object.assign(it, res.idea);
    baseVersion = res.version || baseVersion;
    if (res.hashes && baseHashes) Object.assign(baseHashes, res.hashes);
    mergeServerIdea(it);
    banner('ok', res.message || 'Done.');
    renderQueue();
  } catch(e){ banner('bad', 'Claim failed: '+e.message); }
}

function openQueue(kind){
  QUEUE = {kind, filter:'', showDone:false, showDeployed:false, mine:false};
  const uat = kind==='uat';
  panelHTML(`<h2>${uat?'UAT Queue':'Toolset Queue'}</h2>
    <p class="small">${uat
      ? 'Every shipped item still waiting on an in-game check, grouped by the '
        + 'character it takes to run it. Fill in <b>who can test</b> on anything '
        + 'in “Any / unspecified” — that is what the grouping is for, and it is '
        + 'what players see on the Recent Updates sign.'
      : 'Everything outstanding that needs the toolset (waypoints, palette, '
        + 'appearance, portraits, voicesets) or a deploy. Ticking a step here '
        + 'writes roadmap.yaml immediately — it does not regenerate or publish.'}</p>
    <div class="qbar">
      <input id="q_filter" placeholder="filter…" autocomplete="off">
      <label class="chk"><input type="checkbox" id="q_done"> show done</label>
      <label class="chk"><input type="checkbox" id="q_awarded"> show deployed ideas</label>
      ${uat && CAN('uat') && ME()
        ? '<label class="chk"><input type="checkbox" id="q_mine"> only mine</label>'
        : ''}
      <button id="q_copy">Copy as checklist</button>
    </div>
    <div class="qbar" style="margin-top:0;"><span class="pf-meta" id="q_count"></span></div>
    <datalist id="q_testers">${knownTesters().map(t=>`<option value="${esc(t)}">`).join('')}</datalist>
    <div id="qresults"></div>
    <div class="bar"><span class="spacer"></span><button id="q_close">Close</button></div>`);
  $('#q_close').onclick=()=>{ closePanel(); };
  $('#q_filter').oninput=e=>{ QUEUE.filter=e.target.value.trim(); renderQueue(); };
  $('#q_done').onchange=e=>{ QUEUE.showDone=e.target.checked; renderQueue(); };
  $('#q_awarded').onchange=e=>{ QUEUE.showDeployed=e.target.checked; renderQueue(); };
  const qm=$('#q_mine');
  if (qm) qm.onchange=e=>{ QUEUE.mine=e.target.checked; renderQueue(); };
  $('#q_copy').onclick=()=>{
    const txt=$('#qresults').dataset.plain||'';
    navigator.clipboard.writeText(txt).then(
      ()=>banner('ok','Checklist copied to the clipboard.'),
      ()=>banner('bad','Could not reach the clipboard — copy from the page instead.'));
  };
  // Delegated so the handlers survive every re-render.
  $('#qresults').addEventListener('change', e=>{
    const t=e.target, id=t.dataset.id, i=+t.dataset.i;
    if (t.classList.contains('q_status')) stepWrite(id, i, {status:t.value});
    else if (t.classList.contains('q_kind')) stepWrite(id, i, {kind:t.value});
    else if (t.classList.contains('q_tester')) stepWrite(id, i, {tester:t.value});
  });
  $('#qresults').addEventListener('click', e=>{
    const c=e.target.closest('.q_claim, .q_release');
    if (c){
      queueClaim(c.dataset.id, +c.dataset.i, c.classList.contains('q_release'));
      return;
    }
    const b=e.target.closest('[data-goto]'); if(!b) return;
    closePanel();
    openIdea(b.dataset.goto);
  });
  renderQueue();
  $('#q_filter').focus();
}

// ---- UAT Review: the admin's side of the tester lane ----------------------
// A tester records a result and lands an UNPAID uat_credits row (see
// _uat_result in the Python half). This is where those get read and paid.
//
// No read endpoint: /api/data already carries the whole document, so the panel
// is a scan over DATA.ideas. Award reuses /api/uat-award -- the one path that
// writes the live meritdb, and the only place `awarded` is ever set.
let REVQ = {showAll:false};

// Every unpaid UAT credit, joined to whatever that player reported on the item.
function reviewRows(){
  const out=[];
  DATA.ideas.forEach(it=>{
    (it.uat_credits||[]).forEach(c=>{
      const who = (typeof c==='string' ? c : (c.player||'')).trim();
      if (!who || (typeof c!=='string' && c.awarded)) return;
      const steps = (it.manual_steps||[]).filter(s=>
        s && typeof s==='object' && s.kind==='uat'
        && (s.tested_by||'').trim().toLowerCase() === who.toLowerCase());
      // A credit somebody typed in by hand has no report behind it. That is
      // legitimate (the admin crediting a player who told them in Discord), so
      // it is shown -- just marked, because there is nothing here to review.
      if (!steps.length && !REVQ.showAll) return;
      out.push({idea:it, player:who, steps});
    });
  });
  const when = r => r.steps.map(s=>s.tested_on||'').sort().pop() || '';
  out.sort((a,b)=> String(when(b)).localeCompare(String(when(a)))
                || String(a.idea.title||'').localeCompare(String(b.idea.title||'')));
  return out;
}

function reviewRowHTML(r){
  const reports = r.steps.map(s=>`
    <div class="qtext">${esc(s.step||'')}
      <span class="ho-badge${s.status==='failed'?' bad':''}">${
        esc(QSTEP_LABEL[s.status]||s.status||'')}</span>
      ${(s.result||'').trim()?`<div class="qresult">${esc(s.result)}</div>`:''}
    </div>`).join('')
    || '<div class="qtext"><span class="small">No recorded result — this credit '
       + 'was added by hand.</span></div>';
  const when = r.steps.map(s=>s.tested_on||'').sort().pop() || '';
  return `<div class="qrow">
    <div class="qmeta">
      <button class="qtitle" data-goto="${esc(r.idea.id)}">${esc(r.idea.title||r.idea.id)}</button>
      <span class="qsub"><b>${esc(r.player)}</b>${when?' · '+esc(when):''}</span>
    </div>
    ${reports}
    <div class="qctl qclaim">
      <button class="rv_award" data-id="${esc(r.idea.id)}"
              data-p="${esc(r.player)}"
              title="Credit 1 merit in the live merit database">Award +1</button>
      <button class="rv_drop" data-id="${esc(r.idea.id)}" data-p="${esc(r.player)}"
              title="Remove the credit without paying it">Dismiss</button>
      <button class="q_open" data-goto="${esc(r.idea.id)}">Open item</button>
    </div>
  </div>`;
}

function renderReview(){
  const box=$('#rv_results'); if(!box) return;
  const rows = reviewRows();
  $('#rv_count').textContent = rows.length
    ? rows.length + (rows.length===1?' credit':' credits') + ' waiting to be paid'
    : 'Nothing waiting.';
  box.innerHTML = rows.length
    ? rows.map(reviewRowHTML).join('')
    : '<p class="small">No unpaid UAT credits. When a tester records a result, '
      + 'it appears here.</p>';
}

function openReview(){
  REVQ = {showAll:false};
  panelHTML(`<h2>UAT Review</h2>
    <p class="small">Every UAT credit that has not been paid, with what the
      tester actually reported. <b>Award +1</b> writes the live merit database;
      <b>Dismiss</b> removes the credit without paying it. Neither touches the
      item's status.</p>
    <div class="qbar">
      <label class="chk"><input type="checkbox" id="rv_all">
        also show credits with no recorded result</label>
      <span class="spacer"></span>
      <span class="pf-meta" id="rv_count"></span>
    </div>
    <div id="rv_results"></div>
    <div class="bar"><span class="spacer"></span><button id="rv_close">Close</button></div>`);
  $('#rv_close').onclick=()=>{ closePanel(); };
  $('#rv_all').onchange=e=>{ REVQ.showAll=e.target.checked; renderReview(); };
  $('#rv_results').addEventListener('click', async e=>{
    const a=e.target.closest('.rv_award'), d=e.target.closest('.rv_drop');
    if (a){ await reviewAward(a.dataset.id, a.dataset.p); return; }
    if (d){ await reviewDismiss(d.dataset.id, d.dataset.p); return; }
    const g=e.target.closest('[data-goto]'); if(!g) return;
    closePanel();
    openIdea(g.dataset.goto);
  });
  renderReview();
}

// Pay one credit. Same endpoint as the form's Award +1 button — meritdb first,
// and the roadmap only records it if that write succeeded (_uat_write).
async function reviewAward(id, player){
  const it = DATA.ideas.find(x=>x.id===id); if(!it) return;
  if (!confirm('Grant 1 merit point to ' + player + ' for validating "'
    + (it.title||id) + '"?\n\nThe game DB is written now; the roadmap only '
    + 'records it if that write succeeds.')) return;
  const ok = await commit('/api/uat-award', false,
                          {stay:true, extra:{idea_id:id, player}});
  if (ok !== false) renderReview();
}

// Drop an unpaid credit. A plain document save — the same thing the form's ×
// button does — so it goes through /api/save and its permission check.
async function reviewDismiss(id, player){
  const it = DATA.ideas.find(x=>x.id===id); if(!it) return;
  if (!confirm('Remove ' + player + "'s unpaid UAT credit on \""
    + (it.title||id) + '"?\n\nTheir recorded result stays on the step; only '
    + 'the credit goes.')) return;
  it.uat_credits = (it.uat_credits||[]).filter(c=>
    (typeof c==='string' ? c : (c.player||'')).trim().toLowerCase()
      !== player.toLowerCase());
  const ok = await commit('/api/save', false, {stay:true});
  if (ok !== false) renderReview();
}

function openGroups(){
  const rows = DATA.vocab.groups.map((g,i)=>`
    <div class="mrow" data-i="${i}">
      <span class="gid" title="${esc(g.id)}">${esc(g.id)}</span>
      <input class="gt" value="${esc(dispAmp(g.title))}">
      <input class="ord" type="number" value="${g.order==null?'':g.order}">
      <span class="use">${DATA.ideas.filter(it=>it.group===g.id).length}</span>
    </div>`).join('');
  panelHTML(`<h2>Manage groups</h2>
    <p class="small">Rename a title or change its order. The <b>id</b> is the stable key
      ideas reference — it can't be changed here. The number is how many ideas use it.</p>
    <div class="mlist" id="grows">${rows}</div>
    <h3 style="font-size:13px;margin:12px 0 4px;">Add a group</h3>
    <div class="mrow">
      <input id="ng_id" class="gid" style="flex:0 0 150px;" placeholder="id (lowercase-hyphen)">
      <input id="ng_title" placeholder="Title (shown on the page)">
      <input id="ng_order" class="ord" type="number" placeholder="ord">
      <button id="ng_add">Add</button>
    </div>
    <div class="hint" id="g_hint"></div>
    <div class="bar"><button class="primary" id="g_save">Save changes</button>
      <span class="spacer"></span><button id="g_close">Close</button></div>`);
  $('#ng_add').onclick=()=>{
    const id=$('#ng_id').value.trim(), title=$('#ng_title').value.trim();
    const ord=$('#ng_order').value.trim();
    if(!/^[a-z0-9-]+$/.test(id)){ $('#g_hint').textContent='id must be lowercase letters/digits/hyphens'; return; }
    if(DATA.vocab.groups.some(g=>g.id===id)){ $('#g_hint').textContent='that id already exists'; return; }
    if(!title){ $('#g_hint').textContent='give the group a title'; return; }
    DATA.vocab.groups.push({id, title:escAmp(title), order: ord===''?null:parseInt(ord,10)});
    openGroups();
  };
  $('#g_save').onclick=()=>{
    document.querySelectorAll('#grows .mrow').forEach(row=>{
      const g=DATA.vocab.groups[+row.dataset.i];
      g.title=escAmp(row.querySelector('.gt').value.trim());
      const o=row.querySelector('.ord').value.trim();
      g.order = o===''?null:parseInt(o,10);
    });
    commit('/api/save'); closePanel();
  };
  $('#g_close').onclick=closePanel;
}

// Epics: umbrella items that ideas hang off via `epic:`. On the published page
// and the in-game sign an epic replaces its children with a single "x/y
// complete" card, so a big multi-part project doesn't spam either surface.
function openEpics(){
  const gopts = g => DATA.vocab.groups.map(x=>
    `<option value="${esc(x.id)}"${x.id===g?' selected':''}>${esc(dispAmp(x.title))}</option>`).join('');
  const rows = (DATA.vocab.epics||[]).map((e,i)=>`
    <div class="mrow" data-i="${i}" style="flex-wrap:wrap">
      <span class="gid" title="${esc(e.id)}">${esc(e.id)}</span>
      <input class="et" value="${esc(dispAmp(e.title||''))}">
      <select class="eg" style="flex:0 0 190px">${gopts(e.group)}</select>
      <span class="use">${DATA.ideas.filter(it=>it.epic===e.id).length}</span>
      <button class="linkbtn edel">remove</button>
      <input class="en" style="flex:1 0 100%" placeholder="public blurb (optional)"
             value="${esc(e.notes||'')}">
    </div>`).join('');
  panelHTML(`<h2>Manage epics</h2>
    <p class="small">An epic groups many ideas into one published card
      (&ldquo;7 / 12 complete&rdquo; with a tick per child, dated by the most recent
      shipped child). The <b>id</b> is the stable key ideas reference; the number is
      how many ideas belong to it. Epics earn no merit &mdash; the child ideas still do.</p>
    <div class="mlist" id="erows">${rows||'<div class="mrow"><span class="use">No epics yet.</span></div>'}</div>
    <h3 style="font-size:13px;margin:12px 0 4px;">Add an epic</h3>
    <div class="mrow">
      <input id="ne_id" class="gid" style="flex:0 0 150px;" placeholder="id (lowercase-hyphen)">
      <input id="ne_title" placeholder="Title (shown on the page)">
      <select id="ne_group" style="flex:0 0 190px">${gopts(DATA.vocab.groups[0]&&DATA.vocab.groups[0].id)}</select>
      <button id="ne_add">Add</button>
    </div>
    <div class="hint" id="e_hint"></div>
    <div class="bar"><button class="primary" id="e_save">Save changes</button>
      <span class="spacer"></span><button id="e_close">Close</button></div>`);
  $('#ne_add').onclick=()=>{
    const id=$('#ne_id').value.trim(), title=$('#ne_title').value.trim();
    if(!/^[a-z0-9-]+$/.test(id)){ $('#e_hint').textContent='id must be lowercase letters/digits/hyphens'; return; }
    if((DATA.vocab.epics||[]).some(e=>e.id===id)){ $('#e_hint').textContent='that id already exists'; return; }
    if(!title){ $('#e_hint').textContent='give the epic a title'; return; }
    DATA.vocab.epics=(DATA.vocab.epics||[]).concat(
      [{id, title:escAmp(title), group:$('#ne_group').value, notes:''}]);
    openEpics();
  };
  document.querySelectorAll('#erows .edel').forEach(b=>b.onclick=()=>{
    const e=DATA.vocab.epics[+b.closest('.mrow').dataset.i];
    const n=DATA.ideas.filter(it=>it.epic===e.id).length;
    if(n>0){ $('#e_hint').textContent=`“${e.id}” is used by ${n} idea(s) — clear their Epic field first`; return; }
    DATA.vocab.epics=DATA.vocab.epics.filter(x=>x.id!==e.id); openEpics();
  });
  $('#e_save').onclick=()=>{
    document.querySelectorAll('#erows .mrow[data-i]').forEach(row=>{
      const e=DATA.vocab.epics[+row.dataset.i];
      e.title=escAmp(row.querySelector('.et').value.trim());
      e.group=row.querySelector('.eg').value;
      e.notes=row.querySelector('.en').value.trim();
    });
    commit('/api/save'); closePanel();
  };
  $('#e_close').onclick=closePanel;
}

function openPlayers(){
  const rows = DATA.vocab.players.map((p,i)=>{
    const n = DATA.ideas.filter(it=>it.player===p).length;
    const reserved = p==='community';
    return `<div class="mrow" data-orig="${esc(p)}">
      <input class="pn" value="${esc(p)}" ${reserved?'disabled':''}>
      <span class="use">${n} ideas</span>
      ${reserved?'<span class="use">(reserved)</span>':'<button class="linkbtn pdel">remove</button>'}
    </div>`;}).join('');
  panelHTML(`<h2>Manage players</h2>
    <p class="small">Rename a submitter and it updates every idea credited to them.
      Add a name below to pre-register someone before they have an idea.</p>
    <div class="mlist" id="prows">${rows}</div>
    <h3 style="font-size:13px;margin:12px 0 4px;">Add a player</h3>
    <div class="mrow"><input id="np_name" placeholder="Submitter name">
      <button id="np_add">Add</button></div>
    <div class="hint" id="p_hint"></div>
    <div class="bar"><button class="primary" id="p_save">Save changes</button>
      <span class="spacer"></span><button id="p_close">Close</button></div>`);
  $('#np_add').onclick=()=>{
    const n=$('#np_name').value.trim();
    if(!n) return;
    if(DATA.vocab.players.includes(n)){ $('#p_hint').textContent='already in the roster'; return; }
    DATA.vocab.players.push(n); openPlayers();
  };
  document.querySelectorAll('#prows .pdel').forEach(b=>b.onclick=()=>{
    const orig=b.closest('.mrow').dataset.orig;
    const n=DATA.ideas.filter(it=>it.player===orig).length;
    if(n>0){ $('#p_hint').textContent=`“${orig}” is used by ${n} idea(s) — rename or reassign first`; return; }
    DATA.vocab.players=DATA.vocab.players.filter(x=>x!==orig); openPlayers();
  });
  $('#p_save').onclick=()=>{
    const names=[];
    for(const row of document.querySelectorAll('#prows .mrow')){
      const orig=row.dataset.orig, inp=row.querySelector('.pn');
      const val=inp.disabled?orig:inp.value.trim();
      if(!val){ $('#p_hint').textContent='names cannot be blank'; return; }
      if(val!==orig) DATA.ideas.forEach(it=>{ if(it.player===orig) it.player=val; });
      names.push(val);
    }
    if(new Set(names).size!==names.length){ $('#p_hint').textContent='two rows ended up with the same name'; return; }
    DATA.vocab.players=names;
    commit('/api/save'); closePanel();
  };
  $('#p_close').onclick=closePanel;
}

// ---- pending DM-delivery merit requests (read-only) ---------------------
function openPending(){
  panelHTML(`<h2>Pending Merit Requests</h2>
    <p class="small">Loading open DM-delivery requests…</p>`);
  api('/api/pending').then(r=>r.json()).then(d=>{
    refreshPending();
    if(!d.available){
      panelHTML(`<h2>Pending Merit Requests</h2>
        <p class="hint">${esc(d.reason||'in-game database unavailable')}</p>
        <div class="bar"><span class="spacer"></span><button id="pr_close">Close</button></div>`);
      $('#pr_close').onclick=closePanel; return;
    }
    const rows=(d.rows||[]).map(t=>{
      const when=(t.requested_at||'').slice(0,16).replace('T',' ');
      return `<tr>
        <td class="muted">#${t.id}</td>
        <td>${esc(t.player_name||'')}</td>
        <td>${esc(t.reward_label||'')}</td>
        <td class="cost">${t.cost}</td>
        <td class="muted">${esc(when)}</td>
        <td>${esc(t.note||'')}</td>
      </tr>`;
    }).join('');
    const body = d.count
      ? `<table class="txns">
          <tr><th>ID</th><th>Player</th><th>Reward</th><th style="text-align:right">Cost</th><th>Requested</th><th>Note</th></tr>
          ${rows}</table>`
      : `<p class="small">No open DM-delivery requests. 🎉</p>`;
    panelHTML(`<h2>${d.count} Pending Merit Request${d.count===1?'':'s'}</h2>
      <p class="small">Open requests awaiting DM delivery (status=pending, needs a DM).
        Read-only — fulfil/cancel them in game.</p>
      ${body}
      <div class="bar"><span class="spacer"></span><button id="pr_close">Close</button></div>`);
    $('#pr_close').onclick=closePanel;
  }).catch(e=>{
    panelHTML(`<h2>Pending Merit Requests</h2>
      <p class="hint">Could not load: ${esc(String(e))}</p>
      <div class="bar"><span class="spacer"></span><button id="pr_close">Close</button></div>`);
    $('#pr_close').onclick=closePanel;
  });
}

// ---- Recent changes: the audit log, read-only ---------------------------
// Deliberately has no controls beyond the day window: this is the record of
// what everyone did, and the one thing it must never offer is a way to change
// it. `audit_view` is an admin+DM capability today; a future `player` role is
// sketched without it, which is why this is a capability and not a role test.
let AUDIT_DAYS_VIEW = 7;

// The audit action verbs are terse by design (they are also what the CLI
// prints). Give them a human label here rather than renaming them in the DB,
// where old rows would then read differently from new ones.
const AUDIT_LABELS = {
  'login.ok':'Signed in', 'login.fail':'Failed sign-in',
  'login.throttled':'Sign-in throttled', 'logout':'Signed out',
  'denied.route':'Denied (route)', 'denied.field':'Denied (field)',
  'roadmap.save':'Saved roadmap', 'roadmap.step':'Ticked a step',
  'roadmap.regenerate':'Regenerated HTML', 'roadmap.publish':'Published',
  'merit.award':'Awarded merit', 'merit.revoke':'Revoked merit',
  'merit.uat_award':'Awarded UAT credit', 'merit.uat_revoke':'Revoked UAT credit',
  'llm.action':'LLM change review', 'palette.refresh':'Refreshed palette map',
  'user.add':'Added user', 'user.passwd':'Changed a password',
  'user.role':'Changed a role', 'user.disable':'Disabled user',
  'user.enable':'Enabled user', 'user.delete':'Deleted user',
  'user.logout':'Revoked sessions'
};
function auditLabel(a){ return AUDIT_LABELS[a] || a; }
// Anything that was refused, or that failed, is worth spotting at a glance.
function auditClass(a){
  if (a.startsWith('denied.') || a === 'login.fail' || a === 'login.throttled')
    return 'bad';
  return '';
}
function auditWhen(ts){
  const d = new Date((ts||0)*1000);
  if (isNaN(d)) return '';
  const p = n => String(n).padStart(2,'0');
  return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} `
       + `${p(d.getHours())}:${p(d.getMinutes())}`;
}

// The Detail cell. For a write that recorded a per-field diff, each idea id
// becomes a button that expands the before/after in place; everything else --
// sign-ins, denials, and any row written before diffs existed -- keeps the
// plain escaped detail string it has always shown. The chips come from
// `diff_ids`, not from parsing `detail`: that text is capped at 8 ids with a
// "(+N more)" tail, so it is lossy and the map is not.
function auditDetailHTML(r){
  const marks = r.diff_ids || {};
  const ids = Object.keys(marks).filter(k=>k);
  if(!ids.length) return esc(r.detail||'');
  ids.sort();
  return ids.map(id=>`<button class="linkbtn idchip" data-audit-diff="${esc(String(r.id))}"
      data-idea="${esc(id)}">${esc(id)} <span class="n">(${marks[id]})</span></button>`).join('');
}

// Word-level highlight for the long text fields (notes, impl_notes), where the
// change is usually a handful of words inside a paragraph and showing two full
// paragraphs side by side tells you nothing. Plain LCS over whitespace tokens.
function wordDiff(a, b){
  const A=String(a).split(/(\s+)/), B=String(b).split(/(\s+)/);
  const n=A.length, m=B.length;
  // Guard the O(n*m) table: past this the two texts share nothing useful anyway.
  if(n*m > 250000) return [esc(a), esc(b)];
  const L=Array.from({length:n+1},()=>new Uint32Array(m+1));
  for(let i=n-1;i>=0;i--) for(let j=m-1;j>=0;j--)
    L[i][j] = A[i]===B[j] ? L[i+1][j+1]+1 : Math.max(L[i+1][j], L[i][j+1]);
  let i=0,j=0,left='',right='';
  const del=t=>t.trim()?`<mark class="d-del">${esc(t)}</mark>`:esc(t);
  const add=t=>t.trim()?`<mark class="d-add">${esc(t)}</mark>`:esc(t);
  while(i<n && j<m){
    if(A[i]===B[j]){ left+=esc(A[i]); right+=esc(B[j]); i++; j++; }
    else if(L[i+1][j] >= L[i][j+1]){ left+=del(A[i]); i++; }
    else { right+=add(B[j]); j++; }
  }
  while(i<n){ left+=del(A[i]); i++; }
  while(j<m){ right+=add(B[j]); j++; }
  return [left, right];
}

// A stored side: JSON-encoded, or null when the field was simply not there.
function auditVal(v){
  if(v===null || v===undefined) return null;
  try { const o=JSON.parse(v); return typeof o==='string' ? o : JSON.stringify(o,null,1); }
  catch(e){ return String(v); }
}
const AUDIT_KIND_NOTE = { added:'new item', removed:'item deleted' };

function auditDiffHTML(d){
  if(!d.ok) return `<p class="hint">Could not read the change detail:
      ${esc(d.reason||'unknown error')}</p>`;
  if(!d.count) return `<p class="small">No field changes were recorded for this
      entry. Diffs are kept for ${d.keep_days} days, and only exist for writes
      made after this feature shipped.</p>`;
  const body = d.rows.map(r=>{
    if(r.field==='_truncated')
      return `<tr><td class="f">—</td><td colspan="2" class="hint">${esc(auditVal(r.after)||'')}</td></tr>`;
    let a=auditVal(r.before), b=auditVal(r.after);
    let ah, bh;
    if(a!==null && b!==null && (a.length>40 || b.length>40)) [ah,bh]=wordDiff(a,b);
    else { ah = a===null?'':esc(a); bh = b===null?'':esc(b); }
    const before = a===null ? '<span class="muted">(not set)</span>'
                            : `<div class="lc-before">${ah}</div>`;
    const after  = b===null ? '<span class="muted">(removed)</span>'
                            : `<div class="lc-after">${bh}</div>`;
    const note = AUDIT_KIND_NOTE[r.kind] ? ` <span class="muted">(${r.kind})</span>` : '';
    return `<tr><td class="f">${esc(r.field)}${note}</td>
        <td class="v">${before}</td><td class="v">${after}</td></tr>`;
  }).join('');
  return `<table class="au-fields">
      <tr><th>Field</th><th>Before</th><th>After</th></tr>${body}</table>`;
}

// Delegated so it survives the table being re-rendered by the day buttons.
function wireAuditDiff(){
  const tbl = $('#au_table'); if(!tbl) return;
  tbl.addEventListener('click', e=>{
    const btn = e.target.closest('[data-audit-diff]'); if(!btn) return;
    const row = btn.closest('tr');
    const open = row.nextElementSibling;
    if(open && open.classList.contains('au-diff')
       && open.dataset.idea === btn.dataset.idea){
      open.remove(); btn.classList.remove('open'); return;
    }
    if(open && open.classList.contains('au-diff')) open.remove();
    row.parentNode.querySelectorAll('.idchip.open').forEach(b=>b.classList.remove('open'));
    btn.classList.add('open');
    const tr = document.createElement('tr');
    tr.className = 'au-diff';
    tr.dataset.idea = btn.dataset.idea;
    tr.innerHTML = `<td colspan="6"><p class="small">Loading changes to
        <code>${esc(btn.dataset.idea)}</code>…</p></td>`;
    row.after(tr);
    api('/api/audit/diff?entry='+encodeURIComponent(btn.dataset.auditDiff)
        +'&idea='+encodeURIComponent(btn.dataset.idea))
      .then(r=>r.json()).then(d=>{
        tr.innerHTML = `<td colspan="6"><p class="small">Changes to
          <code>${esc(btn.dataset.idea)}</code> in this write:</p>
          ${auditDiffHTML(d)}</td>`;
      }).catch(err=>{
        tr.innerHTML = `<td colspan="6"><p class="hint">Could not load:
          ${esc(String(err))}</p></td>`;
      });
  });
}

function openAudit(days){
  AUDIT_DAYS_VIEW = days || AUDIT_DAYS_VIEW;
  panelHTML(`<h2>Recent changes</h2><p class="small">Loading the audit log…</p>`);
  api('/api/audit?days='+encodeURIComponent(AUDIT_DAYS_VIEW))
    .then(r=>r.json()).then(d=>{
    const close = `<div class="bar"><span class="spacer"></span>
      <button id="au_close">Close</button></div>`;
    if(!d.available){
      panelHTML(`<h2>Recent changes</h2>
        <p class="hint">Could not read the audit log: ${esc(d.reason||'unknown error')}</p>
        ${close}`);
      $('#au_close').onclick=closeAudit; return;
    }
    const rows=(d.rows||[]).map(r=>`<tr class="${auditClass(r.action||'')}">
        <td class="muted nw">${esc(auditWhen(r.ts))}</td>
        <td>${esc(r.username||'—')}</td>
        <td class="muted">${esc(r.role||'')}</td>
        <td class="nw">${esc(auditLabel(r.action||''))}</td>
        <td class="det">${auditDetailHTML(r)}</td>
        <td class="muted nw">${esc(r.ip||'')}</td>
      </tr>`).join('');
    const body = d.count
      ? `<table class="txns audit" id="au_table">
          <tr><th>When</th><th>Who</th><th>Role</th><th>What</th>
              <th>Detail</th><th>From</th></tr>
          ${rows}</table>`
      : `<p class="small">Nothing recorded in the last ${d.days} days.</p>`;
    const more = d.truncated
      ? `<p class="hint">Showing the newest ${d.limit} entries only — there are
           more in this window. <code>python3 bin/roadmap-users.py audit</code>
           reads the full log.</p>` : '';
    panelHTML(`<h2>Recent changes</h2>
      <p class="small">The last ${d.days} days of the editor's audit log, newest
        first — every sign-in, save, publish and merit payment, by whoever made
        it. Read-only. Click an idea id in <b>Detail</b> to see exactly which
        fields that write changed, and what they were before.</p>
      ${body}${more}
      <div class="bar">
        <button id="au_7" class="linkbtn">7 days</button>
        <button id="au_30" class="linkbtn">30 days</button>
        <span class="spacer"></span>
        <button id="au_close">Close</button></div>`);
    wireAuditDiff();
    $('#au_7').onclick=()=>openAudit(7);
    $('#au_30').onclick=()=>openAudit(30);
    $('#au_close').onclick=closeAudit;
  }).catch(e=>{
    panelHTML(`<h2>Recent changes</h2>
      <p class="hint">Could not load: ${esc(String(e))}</p>
      <div class="bar"><span class="spacer"></span><button id="au_close">Close</button></div>`);
    $('#au_close').onclick=closeAudit;
  });
}
function closeAudit(){ closePanel(); }

// Regenerate/Publish act on the whole file, so they live in the navigator and
// work from any tab (commit() folds the open form in when one is on screen).
$('#regen').onclick = ()=>commit('/api/regenerate');
$('#publish').onclick = ()=>{
  if(!confirm('Regenerate, publish the roadmap into the local docs/ AND the LIVE public wiki, sync the local in-game Recent Updates DB, commit & git push both repos?')) return;
  commit('/api/publish');
};
// Carry the fragment into the login page, which hands it back on success --
// a plain <a href="/login"> would drop it and land a staff member on the board
// instead of the idea they were reading.
$('#pb_login').onclick=(e)=>{
  e.preventDefault();
  location.href = '/login' + (location.hash || '');
};

$('#logout').onclick=async ()=>{
  if (!confirm('Sign out of the roadmap editor?')) return;
  try { await fetch('/api/logout', {method:'POST',
        headers:{'Content-Type':'application/json'}, body:'{}'}); } catch(e){}
  location.href = '/login';
};

// ---- Navigation history ---------------------------------------------------
// ServiceNow's navigation_history: what this user last looked at, kept
// SERVER-side (auth.sqlite3) so it follows the account between browsers and
// machines rather than living in one browser's localStorage. Writes are
// fire-and-forget — a history row is never worth failing, or even reporting on,
// the navigation it describes.
let HISTORY = [];
let histTimer = null;

function recordVisit(t){
  if (!t) return;
  // History is per ACCOUNT, and /api/history is gated on `view`. A logged-out
  // viewer has neither, so firing it would be a 403 per tab click -- a banner
  // storm in the page and nothing in the log worth having. Same reasoning as
  // refreshPending()'s merit_view guard.
  if (!CAN('view')) return;
  clearTimeout(histTimer);
  const row = {kind: t.kind, ref: t.ref || t.key, title: t.title,
               route: keyToRoute(t.key)};
  // Debounced: clicking through four tabs in two seconds is one intent, and
  // the top of the list should end up on the tab you stopped at.
  histTimer = setTimeout(()=>{
    // Optimistic local insert so the panel is right without a round trip.
    HISTORY = [row].concat(HISTORY.filter(h=>!(h.kind===row.kind && h.ref===row.ref)))
                   .slice(0, 50);
    if (!$('#navhist').hidden) renderHistory();
    api('/api/history', {method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify(row)}).catch(()=>{});
  }, 700);
}

function fetchHistory(){
  if (!CAN('view')) return Promise.resolve();   // see recordVisit()
  return api('/api/history').then(r=>r.json()).then(d=>{
    HISTORY = d.rows || [];
    if (!$('#navhist').hidden) renderHistory();
  }).catch(()=>{});
}

function agoText(ts){
  const s = Math.max(0, Math.floor(Date.now()/1000) - (ts||0));
  if (s < 60) return 'just now';
  if (s < 3600) return Math.floor(s/60)+'m ago';
  if (s < 86400) return Math.floor(s/3600)+'h ago';
  return Math.floor(s/86400)+'d ago';
}

function renderHistory(){
  const box = $('#navhist');
  if (!HISTORY.length){
    box.innerHTML = '<p class="small" style="padding:8px 12px;color:var(--mut)">'
      + 'Nothing yet — the ideas and pages you open show up here.</p>';
    return;
  }
  box.innerHTML = HISTORY.map(h=>`<button class="histrow" data-route="${esc(h.route)}">
      <span class="ht">${esc(h.title || h.ref)}</span>
      <span class="hm">${esc(h.kind)}${h.ts?' · '+esc(agoText(h.ts)):''}</span>
    </button>`).join('')
    + `<div class="bar" style="padding:6px 12px"><span class="spacer"></span>
       <button id="hist_clear" class="linkbtn">Clear history</button></div>`;
  box.querySelectorAll('.histrow').forEach(b=>{
    b.onclick = ()=>openTab(routeToKey(b.dataset.route));
  });
  $('#hist_clear').onclick = ()=>{
    HISTORY = []; renderHistory();
    api('/api/history/clear', {method:'POST',
        headers:{'Content-Type':'application/json'}, body:'{}'}).catch(()=>{});
  };
}

// ---- Navigator ------------------------------------------------------------
// Every navigator entry with a data-route opens a workspace tab. The three
// external links are plain anchors with target="_blank" and are deliberately
// NOT routed — the wiki and the public roadmap are other sites, and the server
// monitor is a separate document meant to sit open on a second screen.
document.querySelectorAll('#navlinks [data-route]').forEach(el=>{
  el.onclick = ()=>openTab(el.dataset.route);
});

// The capability a route needs, taken from its navigator link's data-cap.
function routeCap(route){
  const el = document.querySelector(`#navlinks [data-route="${route}"]`);
  return el ? (el.dataset.cap || '') : '';
}

function markNavActive(){
  const route = activeKey && !activeKey.startsWith('idea:') ? activeKey : null;
  document.querySelectorAll('#navlinks [data-route]').forEach(el=>{
    el.classList.toggle('on', el.dataset.route === route);
  });
}

// Type-to-filter the link list, ServiceNow's "Filter navigator". Sections whose
// links all fall away go with them.
$('#navq').oninput = ()=>{
  const q = $('#navq').value.trim().toLowerCase();
  document.querySelectorAll('#navlinks .navsec').forEach(sec=>{
    let live = 0;
    sec.querySelectorAll('.navlink').forEach(a=>{
      // Never REVEAL something the capability sweep hid: that is the security
      // boundary's UI half, and a search box must not reopen it.
      if (a.dataset.cap && !CAN(a.dataset.cap)) return;
      const hit = !q || a.textContent.toLowerCase().includes(q);
      a.style.display = hit ? '' : 'none';
      if (hit) live++;
    });
    sec.style.display = live ? '' : 'none';
  });
};

// Navigator modes: All (the links) and History (where you have been).
function navMode(mode){
  const hist = mode === 'hist';
  $('#nav_all').classList.toggle('on', !hist);
  $('#nav_hist').classList.toggle('on', hist);
  $('#navlinks').hidden = hist;
  $('#navhist').hidden = !hist;
  $('#navq').style.display = hist ? 'none' : '';
  if (hist) renderHistory();
}
$('#nav_all').onclick = ()=>navMode('all');
$('#nav_hist').onclick = ()=>navMode('hist');

// ---- Navigator width + collapse ------------------------------------------
const NAV_LS = 'roadmap.nav';
function saveNav(){
  try { localStorage.setItem(NAV_LS, JSON.stringify({
    w: parseInt(document.body.style.getPropertyValue('--navw'), 10) || 260,
    collapsed: document.body.classList.contains('nav-collapsed'),
  })); } catch(e){}
}
function loadNav(){
  let s = {};
  try { s = JSON.parse(localStorage.getItem(NAV_LS) || '{}'); } catch(e){}
  setNavWidth(s.w || 260);
  document.body.classList.toggle('nav-collapsed', !!s.collapsed);
  syncNavToggle();
}
function setNavWidth(px){
  document.body.style.setProperty('--navw', Math.max(180, Math.min(560, px)) + 'px');
}
function syncNavToggle(){
  const on = document.body.classList.contains('nav-collapsed');
  const b = $('#navtoggle');
  b.innerHTML = on ? '&#9206;' : '&#9204;';
  b.title = on ? 'Expand the navigator back to the left' : 'Collapse the navigator to a top bar';
}
$('#navtoggle').onclick = ()=>{
  document.body.classList.toggle('nav-collapsed');
  syncNavToggle(); saveNav();
};
(function(){
  const grip = $('#navdrag');
  grip.onpointerdown = e => {
    if (document.body.classList.contains('nav-collapsed')) return;
    e.preventDefault();
    grip.setPointerCapture(e.pointerId);
    grip.classList.add('dragging');
    const move = ev => setNavWidth(ev.clientX);
    const up = () => {
      grip.classList.remove('dragging');
      grip.removeEventListener('pointermove', move);
      grip.removeEventListener('pointerup', up);
      saveNav();
    };
    grip.addEventListener('pointermove', move);
    grip.addEventListener('pointerup', up);
  };
  // Double-click the divider to collapse, the way a split pane usually does.
  grip.ondblclick = ()=>$('#navtoggle').click();
})();

// ---- Routing --------------------------------------------------------------
// ONE delegated handler is what makes `#idea-<id>` work everywhere: the
// Duplicates view, a queue's "go to" link, and — the case with no other fix —
// an anchor inside a rich-text `notes` body the admin wrote months ago.
// openIdeaLink() still emits exactly the markup it always did, so nothing in
// roadmap.yaml has to be migrated.
document.addEventListener('click', e => {
  const a = e.target.closest('a[href]'); if (!a) return;
  if (a.target === '_blank') return;              // the three external links
  const href = a.getAttribute('href') || '';
  if (!href.startsWith('#') && !href.startsWith('/#')) return;
  e.preventDefault();
  openTab(routeToKey(href));
});

window.addEventListener('hashchange', ()=>{
  const key = routeToKey(location.hash);
  if (key !== activeKey) openTab(key);
});

// Background poll: notice an external edit (Claude, hand-edit, another tab) and
// warn passively. Paused while a modal is open, and never clobbers a live
// conflict banner. The Save/Force flow is the hard guard; this is just a nudge.
setInterval(async ()=>{
  if ($('#modal').classList.contains('show')) return;
  try{
    const d=await (await api('/api/version')).json();
    if (d.version && baseVersion && d.version!==baseVersion){
      const b=$('#banner');
      if (!b.querySelector('.bar button')){   // don't stomp an active conflict banner
        // A public viewer has no edits to merge and no file to reason about --
        // "roadmap.yaml changed on disk" would be a warning about somebody
        // else's working copy. They just need to know the page is behind.
        banner('warn', PUBLIC_MODE()
          ? 'The roadmap has been updated — reload to see the latest.'
          : 'roadmap.yaml changed on disk (external edit) — Reload '
            +'to see it. Your edits are safe: a Save merges around changes to '
            +'other items, and only warns if the same item was edited on both sides.');
      }
    }
  }catch(e){}
}, 15000);

// Capabilities come from the page itself (see the me-boot script in <head>),
// so the chrome is correct at first paint instead of after /api/data returns --
// a request that normalizes ~600 ideas and fingerprints every one of them, i.e.
// seconds on a slow link. load() applies them again from its own response,
// which is what picks up a role changed server-side mid-session.
//
// If the injection ever fails, __ME is null, CAN() stays false, the cloak is
// never lifted here, and the page corrects itself when /api/data lands.
// Degraded, not open.
if (window.__ME) { DATA.me = window.__ME; applyCapabilities(); }

// ---- Boot -----------------------------------------------------------------
// Board and List first and in that order: they are the two fixed tabs, so the
// tab bar always reads Board · List · (whatever you opened). Then whatever the
// URL asked for — which is how a pasted `…/#idea-<id>` link lands on the idea
// instead of, as it did until now, silently on the board.
loadFilters();
loadNav();
// READ THE FRAGMENT FIRST. activate() keeps the URL in step with the front tab
// via history.replaceState(), so opening List and then Board rewrites the bar
// to `#board` — and reading location.hash after that returns the tab we just
// opened, never the `#idea-<id>` the admin actually pasted. That is why a deep
// link in a fresh tab landed on the board and only worked on a SECOND attempt:
// re-typing the same URL into an already-loaded page is a hashchange, and the
// hashchange listener was the only code that ever saw the real fragment.
const bootKey = routeToKey(location.hash);
SAVED_TABS = loadTabs();
const RESTORED_IDEA_TABS = [];
openTab('list');
openTab('board');
// Reopen the tab set from last time. The URL fragment still wins for which one
// is in front, and a route this account may not use is refused by openTab()
// exactly as a hand-typed one is.
(SAVED_TABS.order || []).forEach(key=>{
  if (typeof key !== 'string' || tabFor(key)) return;
  const t = openTab(key);
  if (t && t.kind === 'idea' && t.key === key) RESTORED_IDEA_TABS.push(t);
});
if (bootKey !== 'board') openTab(bootKey);
else if (SAVED_TABS.active && tabFor(SAVED_TABS.active)
         && !location.hash) activate(SAVED_TABS.active);
TABS_BOOTING = false;
saveTabs();
load().then(()=>{
  // An `idea:<id>` restored from localStorage whose id is gone (renamed,
  // merged as a duplicate, deleted) would sit there accusing the admin of a
  // bad link they never clicked. The file is loaded now, so it can be told
  // apart from "not loaded yet" — drop it, unless it is the tab in front.
  RESTORED_IDEA_TABS.forEach(t=>{
    if (t.unresolved && t.key !== activeKey && TABS.indexOf(t) >= 0){
      TABS.splice(TABS.indexOf(t), 1); t.pane.remove();
    }
  });
  renderTabBar(); saveTabs();
  return fetchHistory();
});
</script>
</body></html>
"""


def main():
    ap = argparse.ArgumentParser(description="Local web editor for roadmap.yaml ideas.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (default 127.0.0.1; the Cloudflare Tunnel "
                         "reaches it there, and public access is meant to arrive "
                         "through the tunnel rather than an open port)")
    ap.add_argument("--serve", action="store_true",
                    help="serve without opening a browser (used by the systemd unit)")
    args = ap.parse_args()

    class Server(ThreadingHTTPServer):
        """ThreadingHTTPServer that does not shout when a client hangs up.

        `_send` already swallows a disconnect on the reply path; this is the
        backstop for a write anywhere else (a static asset, a body read that
        dies mid-stream). Everything that is NOT a dropped connection still
        gets the full traceback, because that is a real bug.
        """

        def handle_error(self, request, client_address):
            if isinstance(sys.exc_info()[1], (BrokenPipeError,
                                              ConnectionResetError)):
                return
            super().handle_error(request, client_address)

    httpd = Server((args.host, args.port), Handler)
    url = f"http://localhost:{args.port}/"
    print(f"Roadmap editor serving on {args.host}:{args.port}  (editing {YAML_PATH})")
    try:
        conn = AUTH.connect()
        n = AUTH.user_count(conn)
        print(f"  auth: {n} account(s) in {AUTH.db_path()}")
        if n == 0:
            # Not a fatal condition — the service must still come up so the
            # login page can say what to do — but it is the whole difference
            # between "working" and "nobody can get in", so shout it.
            print("  " + AUTH.bootstrap_hint().replace("\n", "\n  "))
    except Exception as exc:  # noqa: BLE001
        print(f"  [warn] auth database unavailable: {exc}", file=sys.stderr)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        try:
            host = socket.gethostname()
            ip = socket.gethostbyname(host)
            print(f"  LAN access: http://{host}:{args.port}/  or  http://{ip}:{args.port}/")
        except Exception:
            pass
        print("  (bound beyond loopback — every request still needs a login, but "
              "the session cookie is sent in the clear over plain HTTP)")
    if not args.serve:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
