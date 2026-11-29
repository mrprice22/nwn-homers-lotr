using Anvil.API;
using Anvil.API.Events;
using NLog;

namespace DungeonSolitaire.Nwn;

/// <summary>
/// The NUI "card table": the primary Dungeon Solitaire interface. It replaced the
/// ds_attack / ds_choice conversations and the examine-the-creature card reading.
///
/// <para>One instance per <see cref="DsSession"/>. Every viewer, whether the active player or a
/// spectator in area017, gets the same layout. Spectators get every action disabled, but
/// clicking a card still drives their own detail pane. All game actions go back through
/// the session, which re-checks that the clicker is the active player and that the engine
/// is still parked on the input the snapshot was taken from.</para>
///
/// <para>Renders only from <see cref="TableSnapshot"/>. The engine runs on another thread,
/// so nothing here reads engine collections. Bind writes are diffed per viewer, which keeps
/// a re-render after every paced beat cheap.</para>
///
/// <para>Long text lives in a wrapping <see cref="NuiText"/> pane. NUI tooltips never wrap
/// and strip newlines, so they only ever carry a card's full name.</para>
/// </summary>
internal sealed class DsTableWindow : IDisposable
{
    private static readonly Logger Log = LogManager.GetCurrentClassLogger();

    private const int Cols = DsConfig.ColumnCount;
    private const int Rows = DsConfig.RowCount;

    // ── Binds (the contract between BuildLayout and Render) ───────────────────
    private static readonly NuiBind<string> Status = new("status");
    private static readonly NuiBind<string> Prompt = new("prompt");
    private static readonly NuiBind<Color> PromptColor = new("prompt_col");

    private static readonly NuiBind<bool>[] StrikeOn = Enumerable.Range(0, Cols).Select(c => new NuiBind<bool>($"strike_on_{c}")).ToArray();
    private static readonly NuiBind<string>[,] TileImg = Grid<string>("t_img");
    private static readonly NuiBind<string>[,] TileName = Grid<string>("t_name");
    private static readonly NuiBind<string>[,] TileStats = Grid<string>("t_stats");
    private static readonly NuiBind<string>[,] TileTip = Grid<string>("t_tip");
    private static readonly NuiBind<bool>[,] TileShow = Grid<bool>("t_show");
    private static readonly NuiBind<bool>[,] TileEnc = Grid<bool>("t_enc");

    private static readonly NuiBind<int> HandCount = new("hand_n");
    private static readonly NuiBind<string> HandImg = new("hand_img");
    private static readonly NuiBind<string> HandLabel = new("hand_lbl");
    private static readonly NuiBind<bool> HandEnc = new("hand_enc");
    private static readonly NuiBind<string> HandTitle = new("hand_title");

    private static readonly NuiBind<string> Detail = new("detail");
    private static readonly NuiBind<bool> UnleashShow = new("unleash_show");
    private static readonly NuiBind<bool> CancelOn = new("cancel_on");

    private static readonly NuiBind<string> ChoiceTitle = new("choice_title");
    private static readonly NuiBind<int> ChoiceCount = new("choice_n");
    private static readonly NuiBind<string> ChoiceLabel = new("choice_lbl");
    private static readonly NuiBind<bool> ChoiceOn = new("choice_on");
    private static readonly NuiBind<bool> ChoiceInfoOn = new("choice_info_on");

    private static readonly NuiBind<int> LogCount = new("log_n");
    private static readonly NuiBind<string> LogText = new("log_txt");
    private static readonly NuiBind<Color> LogColor = new("log_col");

    private static readonly NuiBind<string> RestartLabel = new("restart_lbl");
    private static readonly NuiBind<bool> RestartShow = new("restart_show");

    private static NuiBind<T>[,] Grid<T>(string prefix)
    {
        var g = new NuiBind<T>[Cols, Rows];
        for (int c = 0; c < Cols; c++)
            for (int r = 0; r < Rows; r++)
                g[c, r] = new NuiBind<T>($"{prefix}_{c}_{r}");
        return g;
    }

    /// <summary>The art area of an "l" portrait texture (128x256, art in the top 128x200).</summary>
    private static readonly NuiRect PortraitRegion = new(0f, 0f, 128f, 200f);

    private static readonly Color Gold = new(255, 215, 0, 255);
    private static readonly Color Lime = new(120, 255, 120, 255);
    private static readonly Color Grey = new(190, 190, 190, 255);
    private static readonly Color Red = new(255, 110, 110, 255);

    // ── State ──────────────────────────────────────────────────────────────────
    private sealed class Viewer
    {
        public required NwPlayer Player;
        public required NuiWindowToken Token;
        public Card? DetailCard;          // what this viewer last clicked (detail pane)
        public bool ConfirmRestart;       // "New game" is a two-click action
        public readonly Dictionary<string, string> Sent = new();   // bind diff cache
    }

    private readonly DsSession _session;
    private readonly Dictionary<uint, Viewer> _viewers = new();
    private readonly LinkedList<(string text, Color color)> _log = new();
    private bool _disposed;

    public DsTableWindow(DsSession session)
    {
        _session = session;
        NwModule.Instance.OnNuiEvent += OnNuiEvent;
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        NwModule.Instance.OnNuiEvent -= OnNuiEvent;
        foreach (Viewer v in _viewers.Values)
            try { v.Token.Close(); } catch { /* player already gone */ }
        _viewers.Clear();
    }

    private static uint Key(NwPlayer p) => p.LoginCreature?.ObjectId ?? 0;

    public bool IsOpenFor(NwPlayer p) => _viewers.ContainsKey(Key(p));

    // ── Open / close ───────────────────────────────────────────────────────────
    /// <summary>Open the table for a player (or re-render it if it is already open).
    /// <paramref name="detail"/> optionally focuses the detail pane on a card.</summary>
    public void Open(NwPlayer player, Card? detail = null)
    {
        if (_disposed || !player.IsValid) return;
        uint key = Key(player);
        if (key == 0) return;

        if (!_viewers.TryGetValue(key, out Viewer? viewer))
        {
            var window = new NuiWindow(BuildLayout(), "Dungeon Solitaire")
            {
                Geometry = new NuiRect(60f, 40f, DsConfig.TableWidth, DsConfig.TableHeight),
                Closable = true,
                Resizable = true,
            };
            if (!player.TryCreateNuiWindow(window, out NuiWindowToken token, DsConfig.TableWindowId))
            {
                Log.Warn($"[DungeonSolitaire] could not open the card table for {player.PlayerName}");
                player.SendServerMessage("The card table will not open.", ColorConstants.Red);
                return;
            }
            viewer = new Viewer { Player = player, Token = token };
            _viewers[key] = viewer;
        }

        if (detail != null) viewer.DetailCard = detail;
        Render(viewer);
        RenderLog(viewer);
    }

    // ── Rendering ──────────────────────────────────────────────────────────────
    /// <summary>Re-render every open table (after a snapshot or a selection change).
    /// Viewers who have left the area have their window closed.</summary>
    public void RenderAll()
    {
        if (_disposed) return;
        foreach (Viewer v in _viewers.Values.ToList())
        {
            if (!InArea(v.Player))
            {
                Close(v);
                continue;
            }
            Render(v);
        }
    }

    private bool InArea(NwPlayer p)
        => p.IsValid && p.ControlledCreature is { IsValid: true } c && c.Area == _session.Board.Area;

    private void Close(Viewer v)
    {
        try { v.Token.Close(); } catch { /* gone */ }
        _viewers.Remove(Key(v.Player));
    }

    private void Render(Viewer v)
    {
        TableSnapshot s = _session.Snapshot;
        bool active = _session.IsActive(v.Player);
        bool canAct = active && !_session.InputInFlight && !s.IsOver;
        Card? selected = _session.SelectedAlly;
        CardView? selView = selected != null ? s.Hand.FirstOrDefault(h => ReferenceEquals(h.Card, selected)) : null;

        // Status + prompt
        Set(v, Status, s.IsOver
            ? $"Game over after {s.Turn} turns  |  Score {s.Score}"
            : $"Turn {s.Turn}   |   Foes remaining {s.FoesRemaining}   |   Library {s.LibraryCount}   |   Graveyard {s.GraveyardCount}");
        (string prompt, Color pc) = PromptFor(s, active, selView);
        Set(v, Prompt, prompt);
        SetColor(v, PromptColor, pc);

        // Enemy board
        bool strikeReady = canAct && s.AwaitingAlly && selView is { InsteadOfAttack: false };
        for (int c = 0; c < Cols; c++)
        {
            Set(v, StrikeOn[c], strikeReady && s.ColumnHasEnemies(c));
            for (int r = 0; r < Rows; r++)
            {
                CardView? cv = s.Enemies[c, r];
                Set(v, TileShow[c, r], cv != null);
                Set(v, TileImg[c, r], cv?.Portrait ?? "");
                Set(v, TileName[c, r], cv?.Name ?? "");
                Set(v, TileStats[c, r], cv?.Stats ?? "");
                Set(v, TileTip[c, r], cv?.Name ?? "");
                Set(v, TileEnc[c, r], cv != null && ReferenceEquals(cv.Card, v.DetailCard));
            }
        }

        // Hand
        Set(v, HandTitle, active ? $"Your allies ({s.Hand.Count})" : $"{_session.ActivePlayerName}'s allies ({s.Hand.Count})");
        SetList(v, HandCount, s.Hand.Count);
        SetArr(v, HandImg, s.Hand.Select(h => h.Portrait));
        SetArr(v, HandLabel, s.Hand.Select(h => h.InsteadOfAttack ? h.Label + "  [Unleash]" : h.Label));
        SetArr(v, HandEnc, s.Hand.Select(h => ReferenceEquals(h.Card, selected)));

        // Detail pane
        Set(v, Detail, DetailText(v, s, active, selView));
        Set(v, UnleashShow, canAct && s.AwaitingAlly && selView is { InsteadOfAttack: true });
        Set(v, CancelOn, canAct && selView != null);

        // Choice panel
        bool choiceOn = canAct && s.HasChoice;
        Set(v, ChoiceTitle, s.HasChoice ? (active ? s.ChoicePrompt : $"{_session.ActivePlayerName} must choose: {s.ChoicePrompt}")
                                        : "No decision pending.");
        SetList(v, ChoiceCount, s.ChoiceLabels.Count);
        SetArr(v, ChoiceLabel, s.ChoiceLabels.Select((l, i) => $"{i + 1}. {l}"));
        SetArr(v, ChoiceOn, s.ChoiceLabels.Select(_ => choiceOn));
        SetArr(v, ChoiceInfoOn, s.ChoiceCards.Select(cv => cv != null));

        // Footer
        Set(v, RestartShow, active);
        Set(v, RestartLabel, v.ConfirmRestart ? "Click again to restart" : "New game");
    }

    private (string, Color) PromptFor(TableSnapshot s, bool active, CardView? sel)
    {
        string who = _session.ActivePlayerName;
        if (s.IsOver)
            return s.IsWin ? ($"Victory! {who} cleared the dungeon - score {s.Score}.", Lime)
                           : ($"Defeat. {who} fell to the dungeon - score {s.Score}.", Red);
        if (_session.InputInFlight || s.Request == null)
            return ("The battle unfolds...", Grey);
        if (!active)
            return (s.HasChoice ? $"Watching {who}'s game - {who} is deciding." : $"Watching {who}'s game.", Grey);
        if (s.HasChoice)
            return ("A decision is needed - choose below.", Gold);
        if (s.AwaitingAlly)
        {
            if (sel == null) return ("Choose an ally from your hand.", Gold);
            return sel.InsteadOfAttack
                ? ($"{sel.Name} is ready. Press Unleash to use its power.", Gold)
                : ($"{sel.Name} is ready. Press Strike above a column.", Gold);
        }
        return ("The battle unfolds...", Grey);
    }

    private string DetailText(Viewer v, TableSnapshot s, bool active, CardView? sel)
    {
        CardView? shown = FindView(s, v.DetailCard) ?? sel;
        string text = shown?.Detail
            ?? "Click any card to read it here.\n\n"
             + "Each turn, pick an ally from your hand and Strike a column: the ally attacks the "
             + "front enemy there. Defeat an enemy to earn its reward and reveal the card behind it. "
             + "Clear every column to win; run out of allies and you lose.";

        if (active && sel is { InsteadOfAttack: false } && s.AwaitingAlly && !_session.InputInFlight)
        {
            text += $"\n\n-- If {sel.Name} strikes --";
            for (int c = 0; c < Cols; c++) text += "\n" + s.StrikePreviews[c];
        }
        return text;
    }

    private static CardView? FindView(TableSnapshot s, Card? card)
    {
        if (card == null) return null;
        for (int c = 0; c < Cols; c++)
            for (int r = 0; r < Rows; r++)
                if (s.Enemies[c, r] is { } e && ReferenceEquals(e.Card, card)) return e;
        return s.Hand.FirstOrDefault(h => ReferenceEquals(h.Card, card))
            ?? s.ChoiceCards.FirstOrDefault(cv => cv != null && ReferenceEquals(cv.Card, card));
    }

    // ── Log pane ───────────────────────────────────────────────────────────────
    public void AppendLog(string text, Color color)
    {
        if (_disposed) return;
        _log.AddLast((text, color));
        while (_log.Count > DsConfig.LogLines) _log.RemoveFirst();
        foreach (Viewer v in _viewers.Values) RenderLog(v);
    }

    private void RenderLog(Viewer v)
    {
        SetList(v, LogCount, _log.Count);
        SetArr(v, LogText, _log.Select(l => l.text));
        v.Token.SetBindValues(LogColor, _log.Select(l => l.color).ToList());
    }

    // ── Bind writes, diffed per viewer ─────────────────────────────────────────
    private static void Set<T>(Viewer v, NuiBind<T> bind, T value)
    {
        string key = value?.ToString() ?? "";
        if (v.Sent.TryGetValue(bind.Key, out string? prev) && prev == key) return;
        v.Sent[bind.Key] = key;
        v.Token.SetBindValue(bind, value);
    }

    private static void SetColor(Viewer v, NuiBind<Color> bind, Color c)
    {
        string key = $"{c.Red},{c.Green},{c.Blue},{c.Alpha}";
        if (v.Sent.TryGetValue(bind.Key, out string? prev) && prev == key) return;
        v.Sent[bind.Key] = key;
        v.Token.SetBindValue(bind, c);
    }

    private static void SetList(Viewer v, NuiBind<int> bind, int count) => Set(v, bind, count);

    private static void SetArr<T>(Viewer v, NuiBind<T> bind, IEnumerable<T> values)
    {
        List<T> list = values.ToList();
        string key = string.Join("\u001f", list.Select(x => x?.ToString() ?? ""));
        if (v.Sent.TryGetValue(bind.Key, out string? prev) && prev == key) return;
        v.Sent[bind.Key] = key;
        v.Token.SetBindValues(bind, list);
    }

    // ── Events ─────────────────────────────────────────────────────────────────
    private void OnNuiEvent(ModuleEvents.OnNuiEvent e)
    {
        if (_disposed || e.Token.WindowId != DsConfig.TableWindowId) return;
        if (!_viewers.TryGetValue(Key(e.Player), out Viewer? v)) return;
        // A stale token (the window of a previous session, or one replaced by a re-open)
        // shares the window id; only the token we hold is this viewer's live window.
        if (e.Token.Token != v.Token.Token) return;

        if (e.EventType == NuiEventType.Close)
        {
            _viewers.Remove(Key(e.Player));
            return;
        }
        // Buttons send Click; the tile portraits (plain NuiImages) send MouseUp.
        bool isTileImageClick = e.EventType == NuiEventType.MouseUp && (e.ElementId ?? "").StartsWith("tile_");
        if (e.EventType != NuiEventType.Click && !isTileImageClick) return;

        string id = e.ElementId ?? "";
        if (id != "restart") v.ConfirmRestart = false;

        TableSnapshot s = _session.Snapshot;
        switch (id)
        {
            case "hand":
                if (e.ArrayIndex >= 0 && e.ArrayIndex < s.Hand.Count)
                {
                    Card card = s.Hand[e.ArrayIndex].Card;
                    v.DetailCard = card;
                    if (_session.IsActive(e.Player)) _session.SelectAlly(card);   // re-renders everyone
                }
                break;

            case "choice":
                if (e.ArrayIndex >= 0) _session.SubmitChoice(e.Player, e.ArrayIndex);
                break;

            case "choice_info":
                if (e.ArrayIndex >= 0 && e.ArrayIndex < s.ChoiceCards.Count && s.ChoiceCards[e.ArrayIndex] is { } ccv)
                    v.DetailCard = ccv.Card;
                break;

            case "unleash":
                _session.Unleash(e.Player);
                break;

            case "cancel":
                if (_session.IsActive(e.Player)) _session.SelectAlly(null);
                break;

            case "restart":
                if (!_session.IsActive(e.Player)) break;
                if (!v.ConfirmRestart) { v.ConfirmRestart = true; break; }
                v.ConfirmRestart = false;
                _session.RequestRestart();
                return;   // the session is being replaced; do not touch this window again

            case "close":
                Close(v);
                return;

            default:
                if (id.StartsWith("strike_") && int.TryParse(id.AsSpan(7), out int col))
                {
                    _session.Strike(e.Player, col);
                }
                else if (id.StartsWith("tile_") && TryParseTile(id, out int tc, out int tr))
                {
                    if (s.Enemies[tc, tr] is { } cv) v.DetailCard = cv.Card;
                }
                break;
        }

        if (_viewers.ContainsKey(Key(e.Player))) Render(v);
    }

    private static bool TryParseTile(string id, out int col, out int row)
    {
        col = row = -1;
        string[] p = id.Split('_');   // tile_<c>_<r>
        return p.Length == 3 && int.TryParse(p[1], out col) && int.TryParse(p[2], out row)
            && col >= 0 && col < Cols && row >= 0 && row < Rows;
    }

    // ── Layout ─────────────────────────────────────────────────────────────────
    // Fixed slots: 5 enemy columns x 4 rows on the left, the hand / detail / choice stack
    // on the right, the log underneath. The hand and the choices are NuiLists, so neither
    // needs a slot cap or paging. The old ds_choice popup paged in tens.
    private static NuiLayout BuildLayout()
    {
        var board = new NuiRow { Height = 560f };
        for (int c = 0; c < Cols; c++) board.Children.Add(BuildColumn(c));

        return new NuiColumn
        {
            Children =
            {
                new NuiRow { Height = 22f, Children = { new NuiLabel(Status) { Height = 22f } } },
                new NuiRow { Height = 26f, Children = { new NuiLabel(Prompt) { Height = 26f, ForegroundColor = PromptColor } } },
                new NuiRow
                {
                    Children =
                    {
                        new NuiGroup { Width = 640f, Height = 570f, Border = true, Layout = board },
                        BuildSidebar(),
                    },
                },
                new NuiRow
                {
                    Height = 112f,
                    Children =
                    {
                        new NuiList(new[]
                        {
                            new NuiListTemplateCell(new NuiLabel(LogText) { ForegroundColor = LogColor }) { VariableSize = true },
                        }, LogCount) { RowHeight = 16f, Height = 112f, Border = true, Scrollbars = NuiScrollbars.None },
                    },
                },
                new NuiRow
                {
                    Height = 32f,
                    Children =
                    {
                        new NuiButton(RestartLabel) { Id = "restart", Width = 200f, Height = 30f, Visible = RestartShow },
                        new NuiSpacer(),
                        new NuiButton("Close") { Id = "close", Width = 120f, Height = 30f },
                    },
                },
            },
        };
    }

    private static NuiColumn BuildColumn(int c)
    {
        var col = new NuiColumn { Width = 122f };
        col.Children.Add(new NuiButton($"Strike {c + 1}") { Id = $"strike_{c}", Height = 28f, Enabled = StrikeOn[c] });
        for (int r = 0; r < Rows; r++)
        {
            col.Children.Add(new NuiGroup
            {
                Height = 128f,
                Border = false,
                Scrollbars = NuiScrollbars.None,
                Visible = TileShow[c, r],
                Layout = new NuiColumn
                {
                    Children =
                    {
                        new NuiRow
                        {
                            Height = 80f,
                            Children =
                            {
                                new NuiSpacer(),
                                // Portraits are 128x256 textures with the art in the top 128x200,
                                // so crop to that region or the padding strip shows. A NuiImage
                                // with an Id still sends mouseup, so the art itself is clickable.
                                new NuiImage(TileImg[c, r])
                                {
                                    Id = $"tile_{c}_{r}", Width = 51f, Height = 80f,
                                    ImageRegion = PortraitRegion, ImageAspect = NuiAspect.Stretch,
                                    Tooltip = TileTip[c, r],
                                },
                                new NuiSpacer(),
                            },
                        },
                        // The name is a button: the guaranteed click target for the detail pane,
                        // and its Encouraged highlight marks the card being read.
                        new NuiButton(TileName[c, r])
                        {
                            Id = $"tile_{c}_{r}", Height = 22f, Tooltip = TileTip[c, r], Encouraged = TileEnc[c, r],
                        },
                        new NuiLabel(TileStats[c, r]) { Height = 16f, HorizontalAlign = NuiHAlign.Center },
                    },
                },
            });
        }
        return col;
    }

    private static NuiColumn BuildSidebar() => new()
    {
        Width = 400f,
        Children =
        {
            new NuiLabel(HandTitle) { Height = 20f },
            new NuiList(new[]
            {
                new NuiListTemplateCell(new NuiImage(HandImg) { ImageRegion = PortraitRegion, ImageAspect = NuiAspect.Stretch }) { Width = 30f },
                new NuiListTemplateCell(new NuiButton(HandLabel) { Id = "hand", Encouraged = HandEnc }) { VariableSize = true },
            }, HandCount) { RowHeight = 50f, Height = 190f, Border = true },

            new NuiText(Detail) { Height = 170f },
            new NuiRow
            {
                Height = 30f,
                Children =
                {
                    new NuiButton("Unleash") { Id = "unleash", Height = 28f, Visible = UnleashShow },
                    new NuiButton("Cancel") { Id = "cancel", Height = 28f, Enabled = CancelOn },
                },
            },
            new NuiLabel(ChoiceTitle) { Height = 20f, ForegroundColor = new Color(255, 215, 0, 255) },
            new NuiList(new[]
            {
                new NuiListTemplateCell(new NuiButton(ChoiceLabel) { Id = "choice", Enabled = ChoiceOn }) { VariableSize = true },
                new NuiListTemplateCell(new NuiButton("?") { Id = "choice_info", Enabled = ChoiceInfoOn, Tooltip = "Show this card's text" }) { Width = 30f },
            }, ChoiceCount) { RowHeight = 30f, Height = 120f, Border = true },
        },
    };
}
