using Anvil.API;
using Anvil.API.Events;
using Anvil.Services;
using NLog;
using NWN.Core;

namespace DungeonSolitaire.Nwn;

/// <summary>
/// Top-level Dungeon Solitaire service: owns the single live session, claims the
/// area for the lever-puller, gates bystanders out, clears the board when the
/// active player leaves or logs out for too long, and routes world clicks on ally
/// creatures (ds_ally_click) into the session's NUI card table.
/// </summary>
[ServiceBinding(typeof(DsManager))]
internal sealed class DsManager
{
    private static readonly Logger Log = LogManager.GetCurrentClassLogger();

    private readonly MainThreadDispatcher _dispatcher;
    private readonly HighScoreStore _scores;

    private NwArea? _area;
    private DsSession? _session;


    // Abandonment tracking for the active player.
    private double _awaySeconds;

    public DsManager(MainThreadDispatcher dispatcher, HighScoreStore scores)
    {
        _dispatcher = dispatcher;
        _scores = scores;
        // Defer scene wiring to the main thread, by which point areas/objects are loaded.
        _dispatcher.Enqueue(WireScene);
        _ = WatchAbandonment();
    }

    private void WireScene()
    {
        _area = NwModule.Instance.Areas.FirstOrDefault(a => a.ResRef == DsConfig.AreaResRef);
        if (_area == null)
        {
            Log.Error($"[DungeonSolitaire] area '{DsConfig.AreaResRef}' not found — plugin idle");
            return;
        }

        foreach (NwPlaceable lever in NwObject.FindObjectsWithTag<NwPlaceable>(DsConfig.LeverTag))
            lever.OnUsed += OnLeverUsed;

        _scores.UpdateSign();
        Log.Info("[DungeonSolitaire] wired Dungeon Solitaire area and lever.");
    }

    // ── Lever: claim / restart / deny ────────────────────────────────────────────
    private void OnLeverUsed(PlaceableEvents.OnUsed evt)
    {
        NwPlayer? pc = evt.UsedBy?.ControllingPlayer;
        if (pc == null || !pc.IsValid) return;

        if (_session is { IsAlive: true })
        {
            // The lever never restarts a running game — that is the card table's two-click
            // "New game" button, so a stray pull can't throw away a game in progress.
            // The active player gets their table back; anyone else gets a read-only view.
            if (_session.ActivePlayer != pc)
                pc.SendServerMessage($"{_session.ActivePlayerName} is playing Dungeon Solitaire right now. "
                                     + "You can watch from the card table; wait for the board to clear to play.", ColorConstants.Orange);
            _session.OpenTable(pc);
            return;
        }

        pc.SendServerMessage("You are now the active Dungeon Solitaire player!", ColorConstants.Lime);
        StartNewGame(pc);
    }

    private void StartNewGame(NwPlayer pc)
    {
        if (_area == null) return;
        EndSession(announce: false);

        Log.Info($"[DungeonSolitaire] StartNewGame for {pc.PlayerName} " +
                 $"(IsDM={pc.IsDM}, IsPlayerDM={pc.IsPlayerDM}).");

        var board = new BoardView(_area);
        var session = new DsSession(pc, board, _dispatcher, _scores, onEnded: () => { },
                                    onRestartRequested: () => RestartFor(pc));
        session.AllySpawnedHook = WireAlly;   // per-ally diagnostics as each spawns
        _session = session;
        _awaySeconds = 0;
        session.Start();
    }

    /// <summary>The card table's confirmed "New game": replace the session, if it is still theirs.</summary>
    private void RestartFor(NwPlayer pc)
    {
        if (_session is not { IsAlive: true } || _session.ActivePlayer != pc || !pc.IsValid) return;
        pc.SendServerMessage("Restarting your game of Dungeon Solitaire...", ColorConstants.Lime);
        StartNewGame(pc);
    }

    private void EndSession(bool announce, string? message = null)
    {
        if (_session == null) return;
        if (announce && message != null)
            foreach (NwPlayer p in NwModule.Instance.Players)
                if (p.IsValid && p.ControlledCreature?.Area == _area)
                    p.SendServerMessage(message, ColorConstants.Yellow);

        _session.Teardown();
        _session = null;
        _awaySeconds = 0;

        // Deferred sweep: the engine background thread may have already queued Board.Sync()
        // calls that will re-spawn card actors after Teardown's Board.Clear(). Because the
        // dispatcher is FIFO, enqueueing here guarantees this runs after those stale items.
        _dispatcher.Enqueue(() =>
        {
            foreach (NwCreature  c in NwObject.FindObjectsWithTag<NwCreature> ("ds_card").ToList()) c.Destroy();
            foreach (NwPlaceable p in NwObject.FindObjectsWithTag<NwPlaceable>("ds_card").ToList()) p.Destroy();
        });
    }

    // ── Abandonment: clear the board if the active player leaves/logs out > 30s ───
    private async Task WatchAbandonment()
    {
        await NwTask.SwitchToMainThread();
        while (true)
        {
            await NwTask.Delay(TimeSpan.FromSeconds(DsConfig.WatchTickSeconds));
            if (_session is not { IsAlive: true }) { _awaySeconds = 0; continue; }

            NwPlayer p = _session.ActivePlayer;
            bool present = p.IsValid && p.ControlledCreature is { IsValid: true } c && c.Area == _area;
            if (present)
            {
                _awaySeconds = 0;
            }
            else
            {
                _awaySeconds += DsConfig.WatchTickSeconds;
                if (_awaySeconds >= DsConfig.AbandonSeconds)
                    EndSession(announce: true, message: "The Dungeon Solitaire board fades away. A new challenger may now play.");
            }
        }
    }

    // ── World click on an ally → the card table ──────────────────────────────────
    // Each hand ally's OnConversation slot (event 5007) runs "ds_ally_click", installed in
    // CardActor.Render. There is no .nss: this [ScriptHandler] answers it. It opens the
    // clicker's card table focused on that ally; for the active player it also selects it.
    // There is no conversation any more, so allies carry no DialogResRef.

    // Diagnostic: log each ally's wiring as it spawns.
    private void WireAlly(NwCreature ally)
    {
        string onDialogue = NWScript.GetEventScript(ally.ObjectId, NWScript.EVENT_SCRIPT_CREATURE_ON_DIALOGUE);
        Log.Info($"[DungeonSolitaire] WireAlly: '{ally.Name}' OnDialogueScript='{onDialogue}'.");
    }

    [ScriptHandler(DsConfig.AllyClickScript)]
    public void AllyClicked(CallInfo info)
    {
        // GetLastSpeaker is the clicker. The IsPC gate keeps overheard SpeakStrings
        // (nMatch == -1, no speaker PC) from firing it.
        uint speaker = NWScript.GetLastSpeaker();
        NwPlayer? pc = speaker.ToNwObject<NwCreature>()?.ControllingPlayer;
        if (pc == null || NWScript.GetIsPC(speaker) == 0) return;
        if (info.ObjectSelf is not NwCreature ally) return;

        if (_session is not { IsAlive: true })
        {
            pc.SendServerMessage("Pull the New Game lever to start a game of Dungeon Solitaire.", ColorConstants.Orange);
            return;
        }
        Log.Info($"[DungeonSolitaire] ally click: {pc.PlayerName} -> '{ally.Name}'");
        _session.OnAllyClicked(pc, ally);   // opens the clicker's table, selects for the active player
    }
}
