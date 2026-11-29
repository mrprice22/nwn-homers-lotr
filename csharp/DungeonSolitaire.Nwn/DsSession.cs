using Anvil.API;
using NLog;
using NWN.Core;
using NwEffect = Anvil.API.Effect;

namespace DungeonSolitaire.Nwn;

/// <summary>
/// One live game of Dungeon Solitaire owned by a single active player.
///
/// The blocking <see cref="GameEngine"/> runs on a background thread; its
/// GameEventBus events are marshalled onto the main thread via the
/// <see cref="MainThreadDispatcher"/>, where they drive the board, VFX, and the
/// effect-pacing / input handshake. This mirrors the Godot front-end's
/// worker-thread + CallDeferred model.
///
/// The player-facing interface is the NUI card table (<see cref="DsTableWindow"/>), rendered
/// from a <see cref="TableSnapshot"/> captured at each point the engine is provably parked.
/// The 3D board (creatures, VFX, burial march) is the spectacle alongside it.
/// </summary>
internal sealed class DsSession : IGameEventListener
{
    private static readonly Logger Log = LogManager.GetCurrentClassLogger();

    public NwPlayer ActivePlayer { get; }
    public string ActivePlayerName { get; }
    public BoardView Board { get; }

    private readonly MainThreadDispatcher _dispatcher;
    private readonly HighScoreStore _scores;
    private readonly System.Action _onEnded;

    private GameEngine _engine = null!;
    private Thread? _thread;
    private volatile bool _alive;
    private int? _pendingColumn;   // column stashed by Strike, consumed on the next SelectColumn
    private bool _recorded;        // guards one-time high-score recording at game over
    private readonly DsTableWindow _table;
    private readonly System.Action _onRestartRequested;

    public DsSession(NwPlayer activePlayer, BoardView board, MainThreadDispatcher dispatcher,
                     HighScoreStore scores, System.Action onEnded, System.Action onRestartRequested)
    {
        ActivePlayer = activePlayer;
        ActivePlayerName = activePlayer.PlayerName;
        Board = board;
        _dispatcher = dispatcher;
        _scores = scores;
        _onEnded = onEnded;
        _onRestartRequested = onRestartRequested;
        _table = new DsTableWindow(this);
    }

    public bool IsAlive => _alive;

    // ── Lifecycle ──────────────────────────────────────────────────────────────
    public void Start()
    {
        _engine = new GameEngine { EffectPacingEnabled = true };
        GameEventBus.Subscribe(this);
        Board.OnAllySpawned += OnAllyCreatureSpawned;
        Board.Sync(_engine);
        _snapshot = TableSnapshot.Capture(_engine);   // engine thread not started yet: safe

        // Relay the engine's GameLogger commentary into the combat log and the table's log pane.
        GameLogger.Log = OnEngineLog;

        Announce($"{ActivePlayerName} sits down to a game of Dungeon Solitaire.");
        _alive = true;
        _table.Open(ActivePlayer);

        _thread = new Thread(RunLoop) { IsBackground = true, Name = "DungeonSolitaireEngine" };
        _thread.Start();
    }

    private void RunLoop()
    {
        try
        {
            while (_alive && !_engine.IsWin && !_engine.IsLoss)
                _engine.RunTurn();
        }
        catch (Exception ex)
        {
            Log.Error(ex, "[DungeonSolitaire] engine loop crashed");
        }
    }

    public void Teardown()
    {
        if (!_alive && _thread == null) return;
        _alive = false;
        GameLogger.Log = (_, _) => { };   // stop relaying engine logs
        GameEventBus.Unsubscribe(this);
        Board.OnAllySpawned -= OnAllyCreatureSpawned;
        // Unblock the engine thread if it is parked on input or effect ack so it can exit.
        try { _engine?.SubmitInput(GameCommand.Confirm); } catch { /* not waiting */ }
        try { _engine?.AcknowledgeEffect(); } catch { /* not waiting */ }
        _thread = null;
        _table.Dispose();
        Board.Clear();
    }

    // ── Card table state (main thread) ─────────────────────────────────────────
    private TableSnapshot _snapshot = TableSnapshot.Empty;

    /// <summary>The last table capture. The window renders only from this.</summary>
    public TableSnapshot Snapshot => _snapshot;

    /// <summary>The ally the active player has picked in the card table, awaiting a Strike/Unleash.</summary>
    public Card? SelectedAlly { get; private set; }

    /// <summary>True from the moment an input is submitted until the engine next asks for one,
    /// so a double click can never submit twice and the table shows "the battle unfolds".</summary>
    public bool InputInFlight { get; private set; }

    public bool IsActive(NwPlayer p) => p.IsValid && ActivePlayer.IsValid && p == ActivePlayer;

    /// <summary>Re-capture the table and re-render every viewer. Main thread, engine parked only.</summary>
    private void Recapture()
    {
        _snapshot = TableSnapshot.Capture(_engine);
        if (SelectedAlly != null && !_snapshot.Hand.Any(h => ReferenceEquals(h.Card, SelectedAlly)))
            SelectedAlly = null;
        _table.RenderAll();
    }

    /// <summary>Lever / world-click entry: open (or refresh) the table for any player in the area.</summary>
    public void OpenTable(NwPlayer player, Card? detail = null) => _table.Open(player, detail);

    /// <summary>
    /// A player clicked an ally creature on the 3D board. Opens their table focused on that
    /// card; for the active player it also selects it, exactly as clicking it in the hand would.
    /// </summary>
    public void OnAllyClicked(NwPlayer player, NwCreature creature)
    {
        Card? card = CardForCreature(creature);
        _table.Open(player, card);
        if (card != null && IsActive(player) && _snapshot.Hand.Any(h => ReferenceEquals(h.Card, card)))
            SelectAlly(card);
    }

    public Card? CardForCreature(NwCreature creature) => Board.ActorFor(creature)?.Card;

    /// <summary>Is the engine parked on exactly the input the current snapshot shows?</summary>
    private bool ParkedOnSnapshot(InputType? type = null)
    {
        InputRequest? live = _engine?.PendingInput;
        return live != null && ReferenceEquals(live, _snapshot.Request) && (type == null || live.Type == type);
    }

    /// <summary>Select (or with null, clear) the active player's ally. Caller has checked IsActive.</summary>
    public void SelectAlly(Card? card)
    {
        if (card != null && !_snapshot.Hand.Any(h => ReferenceEquals(h.Card, card))) return;
        SelectedAlly = card;
        _table.RenderAll();
    }

    public static bool IsInsteadOfAttack(Card card)
        => card.attackEffect?.triggerWhen == TriggerWhen.InsteadOfAttack;

    /// <summary>Card table "Strike N": the selected ally attacks column <paramref name="col"/>.</summary>
    public void Strike(NwPlayer player, int col)
    {
        Card? card = SelectedAlly;
        if (!IsActive(player) || InputInFlight || card == null || IsInsteadOfAttack(card)) return;
        if (col < 0 || col >= DsConfig.ColumnCount || !_snapshot.ColumnHasEnemies(col)) return;
        if (!ParkedOnSnapshot(InputType.SelectAlly)) return;
        int idx = _engine.Hand.cards.IndexOf(card);   // engine parked on SelectAlly: safe
        if (idx < 0) return;

        InputInFlight = true;
        SelectedAlly = null;
        _pendingColumn = col;                       // consumed by the upcoming SelectColumn request
        Board.Actors.TryGetValue(card, out CardActor? actor);
        _table.RenderAll();
        _dispatcher.Enqueue(async () =>
        {
            if (actor != null) await Board.AnimateAttack(actor, col, _engine);
            _engine.SubmitInput(new GameCommand(idx));
        });
    }

    /// <summary>Card table "Unleash": the selected InsteadOfAttack ally uses its power (no column).</summary>
    public void Unleash(NwPlayer player)
    {
        Card? card = SelectedAlly;
        if (!IsActive(player) || InputInFlight || card == null || !IsInsteadOfAttack(card)) return;
        if (!ParkedOnSnapshot(InputType.SelectAlly)) return;
        int idx = _engine.Hand.cards.IndexOf(card);
        if (idx < 0) return;

        InputInFlight = true;
        SelectedAlly = null;
        _pendingColumn = null;                      // InsteadOfAttack: engine skips column selection
        _table.RenderAll();
        _dispatcher.Enqueue(() => _engine.SubmitInput(new GameCommand(idx)));
    }

    /// <summary>Card table choice list: resolve the pending secondary choice with option <paramref name="index"/>.</summary>
    public void SubmitChoice(NwPlayer player, int index)
    {
        if (!IsActive(player) || InputInFlight || !_snapshot.HasChoice) return;
        if (index < 0 || index >= _snapshot.ChoiceLabels.Count) return;
        if (!ParkedOnSnapshot() || !IsSecondaryChoice(_engine.PendingInput)) return;

        InputInFlight = true;
        _table.RenderAll();
        _engine.SubmitInput(new GameCommand(index));
    }

    /// <summary>Card table "New game" (confirmed). DsManager tears this session down and starts
    /// a fresh one, so it is deferred off the NUI event that asked for it.</summary>
    public void RequestRestart() => _dispatcher.Enqueue(_onRestartRequested);

    // ── Engine events (raised on the background thread) ──────────────────────────
    public void OnGameEvent(GameEvent e)
    {
        switch (e.EventType)
        {
            case GameEventType.InputRequested:
                HandleInputRequest(e.Request);
                break;

            case GameEventType.EffectActivated:
            {
                Card? src = e.Source;
                string? fx = e.Effect?.name;
                if (e.PacingRequired)
                    _dispatcher.Enqueue(async () =>
                    {
                        // Safe to read engine state: it is blocked awaiting this effect's ack.
                        Board.Sync(_engine);
                        Recapture();
                        PlayEffectVfx(src, fx);
                        await NwTask.Delay(TimeSpan.FromSeconds(DsConfig.EffectActivatedPause));
                        _engine.AcknowledgeEffect();
                    });
                break;
            }

            case GameEventType.EffectResolved:
                if (e.PacingRequired)
                    _dispatcher.Enqueue(async () =>
                    {
                        await NwTask.Delay(TimeSpan.FromSeconds(DsConfig.EffectResolvedPause));
                        _engine.AcknowledgeEffect();
                    });
                break;

            case GameEventType.CardDamaged:
            {
                Card? tgt = e.Targets.FirstOrDefault();
                _dispatcher.Enqueue(() =>
                {
                    if (tgt != null && Board.Actors.TryGetValue(tgt, out CardActor? a) && a.Obj is { IsValid: true })
                        a.Obj.ApplyEffect(EffectDuration.Instant, NwEffect.VisualEffect(Vfx.MeleeImpact));
                });
                break;
            }

            case GameEventType.CardZoneChanged:
                // A card just died / was spent → play its in-place death feedback now and
                // leave the body where it fell; the end-of-turn handler marches it to the
                // graveyard. Only reads event fields + the actor dict (no engine state).
                if (e.ToZone == CardZone.Graveyard)
                {
                    Card? dead = e.Source;
                    _dispatcher.Enqueue(() => Board.MarkPendingBurial(dead));
                }
                break;

            // CardRevealed / CardRepositioned / CardHealed fire while the engine thread is
            // still running, so we do NOT read engine state here. The board is reconciled at
            // the next safe point (paced effect beat, turn-end, game-over), where the engine
            // is provably blocked. Win/loss is likewise finalised in the turn-end handler, the
            // first point after game over where the engine is parked.
        }
    }

    private void HandleInputRequest(InputRequest req)
    {
        switch (req.Type)
        {
            case InputType.SelectAlly:
                // Engine is blocked here — safe to reconcile the board to the new turn's state.
                // Resolved in the card table: pick an ally, then Strike a column (or Unleash).
                _dispatcher.Enqueue(() =>
                {
                    Board.Sync(_engine);
                    InputInFlight = false;
                    Recapture();
                });
                break;

            case InputType.SelectColumn:
                _dispatcher.Enqueue(() =>
                {
                    int col = _pendingColumn ?? 0;
                    _pendingColumn = null;
                    if (col < 0 || col >= _engine.EnemyColumns.Count) col = 0;
                    _engine.SubmitInput(new GameCommand(col));
                });
                break;

            case InputType.AcknowledgeTurnEnd:
                _dispatcher.Enqueue(async () =>
                {
                    Board.Sync(_engine);                       // engine blocked here — safe snapshot
                    Board.MarchPendingToGraveyard();           // dead enemies + spent ally run to the pile
                    Recapture();
                    bool over = _engine.IsWin || _engine.IsLoss;
                    if (over && !_recorded)
                    {
                        _recorded = true;
                        _scores.Record(ActivePlayerName, _engine.Score, _engine.turn, _engine.IsWin);
                        Announce(_engine.IsWin
                            ? $"Victory! {ActivePlayerName} cleared the dungeon — score {_engine.Score}."
                            : $"Defeat. {ActivePlayerName} fell to the dungeon — score {_engine.Score}.");
                    }
                    await NwTask.Delay(TimeSpan.FromSeconds(over ? DsConfig.GameOverHold : DsConfig.TurnEndHold));
                    _engine.SubmitInput(GameCommand.Confirm);
                });
                break;

            default:
                // Secondary effect-driven choices (discard / pick target / effect order / yes-no):
                // shown as a list in the card table. Engine is blocked here, so the request's
                // option lists are safe to read. The game cannot move on without an answer, so
                // the active player's table is (re)opened if they had closed it.
                _dispatcher.Enqueue(() =>
                {
                    InputInFlight = false;
                    Recapture();
                    if (ActivePlayer.IsValid && ActivePlayer.ControlledCreature?.Area == Board.Area)
                        _table.Open(ActivePlayer);
                });
                break;
        }
    }

    // ── Secondary-choice helpers (used by TableSnapshot) ─────────────────────────
    public static bool IsSecondaryChoice(InputRequest? req) => req != null && req.Type is
        InputType.SelectCardFromHand or InputType.SelectCardFromGraveyard or
        InputType.SelectEnemy or InputType.SelectEffect or InputType.SelectChoice;

    public static List<string> OptionLabels(InputRequest req)
    {
        var labels = new List<string>();
        switch (req.Type)
        {
            case InputType.SelectEffect:
                foreach (CardEffect ce in req.EffectOptions ?? new List<CardEffect>())
                    labels.Add($"{ce.effect.name} - {ce.card.name}");
                break;
            case InputType.SelectChoice:
                labels.AddRange(req.StringOptions ?? new List<string>());
                break;
            default:
                bool asEnemy = req.ShowCardsAsEnemies || req.Type == InputType.SelectEnemy;
                foreach (Card c in req.CardOptions ?? new List<Card>())
                    labels.Add(CardCreatureMap.PlainLabel(c, asEnemy));
                break;
        }
        return labels;
    }

    private void PlayEffectVfx(Card? source, string? effectName)
    {
        if (source != null && Board.Actors.TryGetValue(source, out CardActor? a) && a.Obj is { IsValid: true })
            a.Obj.ApplyEffect(EffectDuration.Instant, NwEffect.VisualEffect(Vfx.ForEffect(effectName)));
    }

    private void OnAllyCreatureSpawned(NwCreature ally) => AllySpawnedHook?.Invoke(ally);

    /// <summary>DsManager wires this to run per-ally diagnostics as each ally NPC spawns.</summary>
    public System.Action<NwCreature>? AllySpawnedHook { get; set; }

    // ── Engine log relay (GameLogger.Log fires on the engine background thread) ──
    /// <summary>
    /// Relay an engine log line into the combat/server message pane for everyone in the
    /// area — the same pane the input prompts use, so all game feedback lives in one place.
    /// Marshals onto the main thread via the dispatcher (in emission order, so it interleaves
    /// correctly with the paced VFX/Sync beats). Suppressed levels are dropped; banners that
    /// span multiple lines are sent one line at a time, colour-keyed by content/level.
    /// </summary>
    private void OnEngineLog(LogLevel level, string message)
    {
        if (DsConfig.SuppressedLogLevels.Contains(level)) return;
        foreach (string raw in message.Split('\n'))
        {
            string line = raw.Trim();
            if (line.Length == 0) continue;
            Color color = LogColors.ForLine(level, line);
            _dispatcher.Enqueue(() => LogToArea(line, color));
        }
    }

    private void LogToArea(string text, Color color)
    {
        if (!_alive) return;
        _table.AppendLog(text, color);
        foreach (NwPlayer p in NwModule.Instance.Players)
            if (p.IsValid && p.ControlledCreature?.Area == Board.Area)
                p.SendServerMessage(text, color);
    }

    // ── Messaging ───────────────────────────────────────────────────────────────
    private void Announce(string msg)
    {
        foreach (NwPlayer p in NwModule.Instance.Players)
            if (p.IsValid && p.ControlledCreature?.Area == Board.Area)
                p.SendServerMessage(msg, ColorConstants.Yellow);
    }
}
