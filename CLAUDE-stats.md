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
