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
- **DDL in `Stats_InitDb()`** (`unpacked/stats_db.nss`), called once from
  `onmoduleload.nss`. Never from `mod_cliententer` (synchronous DDL on the login frame
  is felt as server lag). Add a collector's `CREATE TABLE IF NOT EXISTS` there; a new
  column on an existing table needs a `PRAGMA table_info`-guarded `ALTER TABLE`
  (see `admin_db.nss`).
- **`stats_db.nss` holds DDL and the DB name only.** Keep each collector's writer in its
  own event script or include, so `stats_db` is included by `onmoduleload` and little
  else.
- **It is an include: editing it needs `repack-homers-lotr-clean`**, then
  `strings onmoduleload.ncs | grep <new table>` on the built module (CLAUDE.md, "Editing
  a `.nss` include"). A stale `onmoduleload.ncs` means the table never exists.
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
