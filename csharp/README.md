# Dungeon Solitaire — NWN integration (`DungeonSolitaire.Nwn`)

An in-process [Anvil](https://nwn-dotnet.github.io/Anvil/) plugin that runs the
`DungeonSolitaire.Core` C# card game inside the NWN module, in the prepped area
**`area017`** ("Dungeon Solitaire"). Cards are portrayed by NWN creatures and
statues instead of sprites. The game is played through an **NUI card table**
(`DsTableWindow.cs`): every decision and all card reading happen in that window,
and the creatures in the room are the spectacle.

The card-game engine (`DungeonSolitaire.Core`) is a separate project —
[**Dungeon Solitaire**](https://github.com/mrprice22/Dungeon-Solitaire), designed
by Steven Hastings and built by James Price. This plugin is just an NWN front-end
for it, the same way that repo's Godot and console front-ends are; it references
`DungeonSolitaire.Core` unmodified. See the in-game **Credits** placeable
(`DS_credits` in `area017`) for the full credits, mirrored from the upstream
console front-end.

> Credits, in brief: **game design** — Steven Hastings; **engine** — James Price
> (with AI assistance from ChatGPT and Claude); **NWN integration** — James Price
> (Homer's Quest) and Claude (Anthropic), which built this Anvil plugin front-end.

## How it plays

1. A player pulls the **DS_NewGame** lever, becomes the *active player*, and the
   **card table** (NUI window `ds_table`) opens.
2. The board renders in the room: five enemy columns at the `DS_C{col}_R{row}`
   waypoints (face-down cards are statues, revealed cards are named NPCs) and the
   player's hand of ally NPCs lined up around `DS_Hand` (they spawn at
   `DS_Hand_SPAWN` and walk in). The card table mirrors it. Each enemy column shows
   up to four cards, each with the portrait of the creature it spawns as (face-down
   cards show the stock "Shadow" portrait as a card back). The hand is a list on the
   right.
3. **Reading cards.** Click any card on the table (portrait or name) and its full
   rules text appears in the wrapping detail pane: stats, plus every effect as
   "Kind - Name: description". Face-down cards never send their real text to the
   client.
4. **Each turn.** Pick an ally in the hand list, or click the ally creature in the
   room, which opens the table and selects it. The detail pane then previews what a
   strike on each column would hit, with the front enemy's "if it survives / if it
   dies" effects. Press **Strike N** above a column, or **Unleash** for an
   InsteadOfAttack ally. The ally lunges, VFX play, and the front enemy takes damage,
   dies or reveals the next card.
5. **Decisions.** When an effect needs a further decision (discard a card, pick a
   target enemy, choose which queued effect fires next, retrieve from the graveyard,
   a yes/no), the options appear as a list on the table. There is no paging, and a
   "?" beside a card option shows that card's text. The table re-opens itself for
   the active player if it was closed, and it never auto-picks.
6. The engine's running commentary (attacks, effects, deaths, rewards, phase
   banners, win/loss) goes to the combat/server pane of everyone in the area, and
   the last few lines also show in the table's log pane. It is colour-coded by
   content and log level (`LogColors`). Verbosity is tunable via
   `DsConfig.SuppressedLogLevels`.
7. A revealed enemy's **NWN hit points track its card health** (current/max
   ratio), so the health bar reflects the card. Cards are `Immortal`/`Plot`; any
   manual player damage is reverted to the engine value. The creature's name and
   description still carry the card text, as flavour on examine.
8. Win by clearing every column; lose if you run out of allies. The score is
   written to the **DS_HighScore** gravestone and persisted.
9. **Bystanders.** Bystanders who pull the lever or click an ally get a
   **read-only** copy of the table (actions disabled; card clicks still show detail
   to them alone). The lever never restarts a running game: **New game** is a
   two-click button on the active player's table. If the active player leaves the
   area or logs out for 30 s, the board clears and every table closes.

## Architecture

| File | Role |
|------|------|
| `DsManager.cs` | Anvil service: wires the lever (start / reopen the table / spectate), owns the single session, clears the board on abandonment, and handles `ds_ally_click`, the `[ScriptHandler]` installed in each ally's OnConversation slot so a world click opens the table. |
| `DsSession.cs` | One live game: runs the blocking `GameEngine` on a background thread and marshals its `GameEventBus` events onto the main thread; drives the effect-pacing / input handshake. Captures a `TableSnapshot` at every parked point and exposes the table's actions (`SelectAlly`, `Strike`, `Unleash`, `SubmitChoice`, `RequestRestart`), each re-checking the active player, the in-flight flag and that the engine is still parked on the snapshot's `InputRequest`. Relays `GameLogger` lines to the combat pane and the table log. |
| `DsTableWindow.cs` | The NUI card table: layout, per-viewer rendering from the snapshot (bind writes diffed per viewer), click routing, spectator read-only mode. |
| `TableSnapshot.cs` | Immutable capture of everything the table shows (columns, fronts, strike previews, hand, pending choice, counters), taken only while the engine is parked. `CardView` hides face-down cards' text. |
| `MainThreadDispatcher.cs` | Serializes engine-thread work onto Anvil's main thread (the NWN analogue of Godot's `CallDeferred`). |
| `BoardView.cs` / `CardActor.cs` | Reconcile engine state to spawned statues/creatures; spawn, reveal, reposition, lunge. `CardActor` also maps card health onto the creature's HP and reverts manual damage. |
| `CardCreatureMap.cs` | Card → creature blueprint resref (real matches + Old-Tagget placeholders), the examine-description text, the `Name (HP x/y)` label, the plain-text NUI labels / detail text, and the portrait cache (learned from each creature as it spawns). |
| `Vfx.cs` / `DsConfig.cs` | Effect→VFX map and the area/tag/timing constants (timings ported from the Godot front-end). |
| `LogColors.cs` | Maps the engine's `LogLevel` to an NWN talk colour, mirroring the upstream console front-end's palette; used to colour the combat-log and table-log lines. |
| `HighScoreStore.cs` | Persists results to JSON under the server plugin-data dir and renders the gravestone description. |

The threading model mirrors `Dungeon-Solitaire.Godot` exactly: the engine blocks
on `RunTurn()`/`SubmitInput`/`AcknowledgeEffect`; we never block Anvil's main
thread, and only read engine collections at points where the engine thread is
provably parked (SelectAlly, secondary choices, paced effect beats, turn-end,
game-over). The card table follows the same rule strictly: it renders only from the
last `TableSnapshot`, never from live engine collections.

### Secondary choices

`InputRequest`s other than the ally/column attack (`SelectCardFromHand`,
`SelectCardFromGraveyard`, `SelectEnemy`, `SelectEffect`, `SelectChoice`) are
captured into the snapshot's choice list while the engine is parked inside
`RequestInput`, so the option lists are safe to read. The table shows them as a
`NuiList`, and a click submits the row index. A pick is accepted only if the live
`PendingInput` is still the very `InputRequest` the snapshot came from (reference
identity), so a stale click can never answer the wrong question. This replaced
the `ds_choice` conversation (custom tokens 5400-5411, pages of ten, re-pop on
close), which was removed along with `ds_attack` (tokens 5420-5440).

### Narration relay (`GameLogger` → combat log + table log)

`DungeonSolitaire.Core` narrates the whole game through its static `GameLogger`
(an `Action<LogLevel,string>` that defaults to a no-op — the upstream console
front-end hooks it to colour-print each line). On `Start()`, `DsSession` installs
its own hook; each line is colour-coded (`LogColors.ForLine`) and sent to the
combat/server pane of everyone in the area, and appended to the card table's log
pane. The hook fires on the engine thread, so lines are marshalled through the
`MainThreadDispatcher` in emission order — they interleave correctly with the
paced VFX/`Board.Sync` beats. `Teardown()` resets the global hook to a no-op.
Suppressed levels live in `DsConfig.SuppressedLogLevels` (default
`{ Debug, Subtle, ExtraInfo }`; drop the last two for full console parity).

## Build

```bash
dotnet build csharp/DungeonSolitaire.Nwn -c Release
```

`NWN.Anvil` is pinned to **8193.37.3** in the `.csproj` — bump it to match your
`nwnxee/unified` image's NWN build if needed. `NWN.Core` (**8193.37.4**) is also
referenced, but **compile-only** (`ExcludeAssets="runtime"`): the plugin calls
`NWScript.SetCustomToken` directly, while the Anvil host supplies the assembly at
runtime, so it is not copied to the output.

## Deploy (server runs the `nwndotnet/anvil` container)

1. The server must boot the Anvil managed host. The plain `nwnxee/unified` image
   does **not** ship Anvil — use the `nwndotnet/anvil` image (set in
   `../server.env` as `NWN_IMAGE`, with `NWNX_DOTNET_SKIP=n`). Anvil plugins live
   under `<server-home>/anvil/Plugins/`.
2. Copy the build output into a plugin folder. **The folder name must match the
   main assembly's filename** (`DungeonSolitaire.Nwn`) — Anvil looks for
   `<folder>/<folder>.dll` and silently skips the folder otherwise:
   The destination is **per season** — take `NWN_RUN_DIR` from that season's
   `server.env`, never a hard-coded path, or you deploy to the wrong instance:
   ```bash
   . ../server.env                                    # this repo's season
   DEST="$NWN_RUN_DIR/anvil/Plugins/DungeonSolitaire.Nwn"
   mkdir -p "$DEST"
   cp bin/Release/net8.0/DungeonSolitaire.Nwn.dll  "$DEST"/
   cp bin/Release/net8.0/DungeonSolitaire.Core.dll "$DEST"/
   ```
   `../bin/season-anvil-fix` does all of this (build included) and restarts the
   season. Note the assembly also carries `ServerRestartManager`, so a season
   missing this plugin has no daily restart and no reboot-on-empty — see
   `../season-cutover-guide.md` §5b.
3. Repack the module so the new GFF assets ship in it:
   ```bash
   nwn-manager repack
   ```
   Module resources: `ds_facedown.utp` (statue), the `ds_*` card creature
   blueprints, and the `area017` placeable descriptions. The interface itself is
   all plugin-side (NUI), so a UI-only change needs no repack — just the DLLs and
   a restart. The allies' `ds_ally_click` OnConversation script is a
   `[ScriptHandler]` in `DsManager`; there is no `.nss` for it, and none is needed.
4. Restart that season's server (`systemctl --user restart
   nwn-season-server@<repo-dir-name>.service`) and check
   `podman logs $NWN_CONTAINER_NAME` for:
   ```
   Loading 1 DotNET plugin/s from: "/nwn/run/anvil/Plugins"
   Registered service "DungeonSolitaire.Nwn.ServerRestartManager"
   [DungeonSolitaire] wired Dungeon Solitaire area and lever.
   ```
   `Loading 0` means Anvil skipped the folder — almost always because its name
   doesn't match the assembly (step 2).

## Regenerating the GFF assets

`ds_facedown.utp.json` is emitted by:

```bash
python3 csharp/DungeonSolitaire.Nwn/gen_gff.py
```

## Known limitations (vertical slice)

- Card HP is **ratio-mapped** onto each creature's natural blueprint max (so the
  wounded states track the card), not an exact 1:1 — and `OnDamaged` can only
  revert manual damage after the fact (Anvil exposes no damage-cancel), so a hit
  may flash before snapping back.
- Column whittling snaps enemy NPCs forward (no walk) when the front card dies;
  the ally lunge and hand rally are the animated beats.
- Replacing Old-Tagget placeholders (Frodo, Merry, Pippin, Eomer, Lurtz, Grima)
  with bespoke blueprints is future work — see `dungeon-solitaire.txt`.
