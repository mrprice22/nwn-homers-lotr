# Season 3 stat collectors — the `statsdb` campaign DB

Season 3 records data the wiki's Hall of Fame and Season Trends can only compute if it
was collected from day one (epic `season3-launch`). Every collector writes to **one
per-season campaign DB, `statsdb`**, and every one has a reader in
`GIT/nwn_manager/bin/nwn_wiki`. A collector only counts from the day it is on the realm,
so it must be on dev before the season is promoted.

## The shared rules

- **Per season, never shared.** `statsdb.sqlite3` lives in the season's own
  `database/` dir. It is never symlinked into `~/.local/share/nwn-shared/` —
  `bin/season-shared-dbs.sh` moves `meritdb` + `admindb` only, and must keep it that way.
  A new season starts with an empty one.
- **Each collector gets its own include; `stats_db.nss` stays untouched.** A new
  collector adds `stats_<name>_inc.nss` holding its `<Name>_InitDb()` (the
  `CREATE TABLE IF NOT EXISTS`) and its writer, `#include "stats_db"` for the
  `STATS_DB` name only. Call the InitDb from `onmoduleload.nss` (an event script) and
  the writer from the event script that owns the moment. Never from `mod_cliententer`
  (synchronous DDL on the login frame is felt as server lag). A new column on an
  existing table needs a `PRAGMA table_info`-guarded `ALTER TABLE` (see `admin_db.nss`).
- **Why: the include trap.** `stats_db.nss` is an include, so changing it changes
  what `onmoduleload.ncs` must contain, and nasher does not reliably recompile a script
  whose include changed (CLAUDE.md, "Editing a `.nss` include") — a stale
  `onmoduleload.ncs` means the table never exists, silently. A brand-new include is
  safe: every consumer has to gain an `#include` line, so its own source changes and
  nasher rebuilds it. That keeps a new collector on the plain gated repack +
  `bin/rebuild-and-arm`. `chest_events` predates the rule and still lives in
  `Stats_InitDb()` — leave it there (moving it is itself an include edit), and treat
  `stats_db.nss`'s header comment ("each collector adds its tables to
  `Stats_InitDb()`") as superseded by this file. Editing an *existing* collector
  include is the same trap: publish with `bin/publish-and-arm --clean --no-hak` and
  `strings` the consumers' `.ncs` in the installed module.
- **No reserved table names** — `meta`, `db`, `migrations` are the engine's in every
  campaign DB and refuse script statements (SQLITE_AUTH 23, silently per statement).
- **No per-hit writes.** One row per deliberate player action or per event that
  matters (a boss kill); anything high-frequency is one upsert into a per-day rollup.
- **Raw facts, not verdicts.** Record who / what / when (`GetPCPublicCDKey`,
  `GetObjectUUID`, unix `at` from `CAST(strftime('%s','now') AS INTEGER)`) and let the
  reader apply every threshold, window and exclusion — retuning then costs a wiki
  rebuild, not a repack.
- **Admins are recorded, and excluded at read time** against `admindb.admins` (plus
  `GetIsDM`). Never skip them in-game: the exclusion list changes, the raw data should
  not.
- **The reader must no-op silently without a `statsdb`** — every season before 3 has
  none.

## Collectors

| table | writer | reader | roadmap |
|---|---|---|---|
| `chest_events` | `don_chest_dist.nss` (Donations Chest `OnInvDisturbed`) | `nwn_wiki/players/chest.py` → Benefactor / Most Generous, "Chest given / taken" | `wiki-chest-stats` |
| `levelups` | `mod_level.nss` (module `OnPlayerLevelUp`) via `stats_lvl_inc.nss` | `nwn_wiki/players/levels.py` → First to 40 / First to 60 | `stat-levelup-log` |
| `boss_kills` | `bst_ondeath.nss` (bestiary OnDeath wrapper) via `stats_boss_inc.nss`; fight clock stamped in `bst_ondamage.nss` | `nwn_wiki/players/bosskills.py` → boss page "Fastest kill", Bosses index column, boss award (table empty until named) | `stat-boss-kill-log` |

### Donations Chest (`chest_events`)

One row per player deposit (`add`) or withdrawal (`remove`) on the Well of Eru chest
(`thewelloferu`, tag `x2_easy_Chest2ff`): account, character UUID, item `GetObjectUUID`,
resref, stack, **true value per unit** (`ForgeItemValue(oItem, TRUE)` — the forge's
override-immune pricing; a bag is one unit worth itself plus its contents) and `stock`.

`stock` separates what a *script* put in the chest: every item created by the dev/test
cheat restock is stamped `STATS_STOCK = 1` (`cheat`), the per-reset donations loot
`2` (`seed`), via the `StatsChest_StockBegin/End` bracket in `don_cheat_close.nss` and
`welloferuenter.nss` (`stats_chest_inc.nss`). The stamp is an item local, so it follows
the item into a pack and the vault; the reader drops `cheat` rows outright.

All credit rules live in `chest.py` and are documented there: credit only when a
**different account** withdraws, own withdrawals cancel, once per item per donor,
deposit→withdraw inside `CHURN_WINDOW_S` ignored on both sides, `VALUE_FLOOR` /
`ITEM_CAP` on each item, admins and DMs excluded. The three numbers are the admin's
call.

Known limits, all of which under-credit (the safe direction): an item that merges into
an existing stack on the way in or out has no UUID left to match; the chest empties at
every reboot, so a donation nobody took before then never pays; a UUID collision at
load (the engine's rule) gives the item a fresh UUID.

### Level-ups (`levelups`)

One row per completed level-up: account, player name, character UUID + name, `is_dm`,
the new total `level` (`GetHitDice`), the `class` taken at that level
(`NWNX_Creature_GetClassByLevel`, informational), `xp` at that moment, unix `at`.
DDL `StatsLvl_InitDb()` and writer `StatsLvl_Record()` live in `stats_lvl_inc.nss`;
`onmoduleload.nss` calls the first, `mod_level.nss` (`Mod_OnPlrLvlUp`) the second.

**One writer, so no double logging.** The HGLL legendary leveler (and its
`HGLL_CommitLevelUp`) is gone — levels 41–60 are ordinary engine levels driven by
`hak_2da/exptable.2da`, so `OnPlayerLevelUp` sees every level 2–60 exactly once. Nothing
in the module levels a PC by script (`NWNX_Creature_LevelUp` has no caller). If a
scripted level-up path is ever added, it must call `StatsLvl_Record()` itself — and must
not also be followed by the engine event, or that level logs twice.

**Delevel / relevel is raw on purpose.** Death XP loss can take a level away (no row:
level-downs are not logged); levelling back up logs that level again. The reader takes
the **first** row per character at or above a level, so a relevel never moves a date and
a level whose own row is missing still counts. Admins and DM rows are dropped at read
time, like every collector; a frozen Hall of Fame counts only level-ups before its
freeze date.

### Boss kills (`boss_kills`)

One row per PC-credited kill of a **Roll-of-the-Fallen registry boss**: canonical
`resref` (+ the `boss_resref` that died, for variants), boss name, area, the killing
blow's character (`killer_uuid` / `_cdkey` / `_player` / `_name`, falling back to the
first contributor), `is_dm` (the killing blow came from a DM or a DM's summon),
`party_n`, `solo`, `party_uuids` / `party_cdkeys` / `party_names` (JSON arrays, same
order, killer included), `started_at`, `fight_s`, `resets`, unix `at`. DDL
`StatsBoss_InitDb()`, stamp `StatsBoss_NoteDamage()` and writer `StatsBoss_Record()`
live in `stats_boss_inc.nss`; `onmoduleload.nss` calls the first, `bst_ondamage.nss`
the second, `bst_ondeath.nss` the third (both bestiary wrappers are standalone event
scripts installed at runtime by `bst_install`, not includes).

- **Party = the bestiary's party.** The `bst_ctrb_N` contributor list on the boss, with
  the killing blow folded in -- the same set `Bst_RecordKill` credits, so the wiki's
  boss figures and the bestiary's Solo/Party counts can never disagree. Like the
  bestiary, a contributor need not be in the area at the kill, and a kill with no PC
  contributor (trap, DM, environment) writes no row.
- **Membership** is `ENR_IsRegistryBoss()` (`enr_inc.nss`): one `respawndb` lookup per
  creature life, cached as `enr_isboss`, already paid by the enrage system for any boss
  a PC hits. The generated registry block is never touched.
- **The fight clock is a local, not a write.** `sbk_t0` is stamped (NWNX
  `GetHighResTimeStamp().seconds`, as `bleeding.nss` does) on the PC hit that opens a
  fight, detected by enr_inc's own marker: `enr_snap` is set by the first PC damage of
  a life and deleted by `ENR_DoReset`. So **a boss that resets** (abandoned for
  `BOSS_RESET_SECONDS`, healed, kit restored, sent home) **restarts its clock** at the
  next hit and bumps `resets` -- a reset fight is a new fight, not a slow one. A boss
  merely **leashed** home keeps its wounds and its clock. The contributor list is the
  bestiary's and is *not* cleared by a reset, so someone who fought before a reset is
  still in the party.
- **No clock, no record.** A boss that dies to its very first hit (no OnDamaged ran)
  logs `started_at` / `fight_s` NULL; the reader never lets it set a fastest kill.
- **Reader rules** (`bosskills.py`): a fastest kill needs a clock, no DM blow and **no
  admin anywhere in the party**; tallies credit each non-admin member once per kill and
  skip DM-blow kills. A frozen Hall of Fame counts only kills before its freeze date.

