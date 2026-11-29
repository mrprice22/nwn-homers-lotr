namespace DungeonSolitaire.Nwn;

/// <summary>
/// What one card looks like on the NUI card table, frozen at the moment the snapshot was
/// taken. A face-down enemy carries NO real card text — its name, stats and detail are
/// the card back's — so hidden information never reaches a client.
/// </summary>
internal sealed record CardView(
    Card Card,
    bool FaceDown,
    bool AsEnemy,
    string Name,
    string Label,
    string Stats,
    string Portrait,
    string Detail,
    bool InsteadOfAttack)
{
    public static CardView Of(Card card, bool asEnemy)
    {
        if (asEnemy && card.columnIndex >= 0 && !card.revealed)
            return new CardView(card, FaceDown: true, AsEnemy: true,
                Name: "Face-down card",
                Label: "Face-down card",
                Stats: "?",
                Portrait: CardCreatureMap.CardBackPortrait,
                Detail: "A face-down card.\n\nDefeat the card in front of it to reveal what lies beneath.",
                InsteadOfAttack: false);

        return new CardView(card, FaceDown: false, AsEnemy: asEnemy,
            Name: card.name,
            Label: CardCreatureMap.PlainLabel(card, asEnemy),
            Stats: CardCreatureMap.TileStats(card, asEnemy),
            Portrait: CardCreatureMap.PortraitFor(card),
            Detail: CardCreatureMap.BuildDetail(card, asEnemy),
            InsteadOfAttack: !asEnemy && DsSession.IsInsteadOfAttack(card));
    }
}

/// <summary>
/// An immutable copy of everything the card table shows, captured on the main thread at
/// a point where the blocking engine is provably parked (the same points that already
/// reconcile the 3D board with <c>BoardView.Sync</c>). The window renders from this and
/// never reads engine collections itself, because between those points the engine thread
/// is free to mutate them.
/// </summary>
internal sealed class TableSnapshot
{
    /// <summary>The input the engine was parked on when captured (null mid-resolution).
    /// Click handlers compare this by reference with the live PendingInput before acting.</summary>
    public InputRequest? Request { get; init; }

    public int Turn { get; init; }
    public int Score { get; init; }
    public bool IsOver { get; init; }
    public bool IsWin { get; init; }
    public int LibraryCount { get; init; }
    public int GraveyardCount { get; init; }
    public int FoesRemaining { get; init; }

    /// <summary>[column, row], row 0 = the front. Null = empty slot.</summary>
    public CardView?[,] Enemies { get; init; } = new CardView?[DsConfig.ColumnCount, DsConfig.RowCount];

    /// <summary>The front (first still-alive) enemy per column — what a strike on it hits.</summary>
    public CardView?[] Fronts { get; init; } = new CardView?[DsConfig.ColumnCount];

    /// <summary>Per column, what a strike on it would hit (see BuildStrikePreview).</summary>
    public string[] StrikePreviews { get; init; } = new string[DsConfig.ColumnCount];

    public IReadOnlyList<CardView> Hand { get; init; } = Array.Empty<CardView>();

    // Secondary choice (discard / graveyard pick / enemy pick / effect order / yes-no).
    public bool HasChoice { get; init; }
    public string ChoicePrompt { get; init; } = "";
    public IReadOnlyList<string> ChoiceLabels { get; init; } = Array.Empty<string>();
    /// <summary>Per option, the card it refers to (for the detail pane), or null for text options.</summary>
    public IReadOnlyList<CardView?> ChoiceCards { get; init; } = Array.Empty<CardView?>();

    public bool AwaitingAlly => Request?.Type == InputType.SelectAlly;

    public bool ColumnHasEnemies(int col) => Fronts[col] != null;

    public static TableSnapshot Empty { get; } = new();

    /// <summary>
    /// Capture the table. MUST be called on the main thread while the engine is parked
    /// (or before its thread has started).
    /// </summary>
    public static TableSnapshot Capture(GameEngine engine)
    {
        var enemies = new CardView?[DsConfig.ColumnCount, DsConfig.RowCount];
        var fronts = new CardView?[DsConfig.ColumnCount];
        var previews = new string[DsConfig.ColumnCount];
        for (int col = 0; col < DsConfig.ColumnCount; col++) previews[col] = BuildStrikePreview(col, null);
        int foes = 0;
        for (int col = 0; col < engine.EnemyColumns.Count && col < DsConfig.ColumnCount; col++)
        {
            List<Card> column = engine.EnemyColumns[col];
            foes += column.Count;
            for (int row = 0; row < column.Count && row < DsConfig.RowCount; row++)
                enemies[col, row] = CardView.Of(column[row], asEnemy: true);
            Card? front = column.FirstOrDefault(c => c.currentHealth > 0);
            if (front != null) fronts[col] = CardView.Of(front, asEnemy: true);
            previews[col] = BuildStrikePreview(col, front);
        }

        InputRequest? req = engine.PendingInput;
        bool choice = DsSession.IsSecondaryChoice(req);

        return new TableSnapshot
        {
            Request = req,
            Turn = engine.turn,
            Score = engine.Score,
            IsOver = engine.IsWin || engine.IsLoss,
            IsWin = engine.IsWin,
            LibraryCount = engine.Library.cards.Count,
            GraveyardCount = engine.Graveyard.cards.Count,
            FoesRemaining = foes,
            Enemies = enemies,
            Fronts = fronts,
            StrikePreviews = previews,
            Hand = engine.Hand.cards.Select(c => CardView.Of(c, asEnemy: false)).ToList(),
            HasChoice = choice,
            ChoicePrompt = choice ? (string.IsNullOrWhiteSpace(req!.Context) ? "Make a choice:" : req.Context) : "",
            ChoiceLabels = choice ? DsSession.OptionLabels(req!) : Array.Empty<string>(),
            ChoiceCards = choice ? ChoiceCardViews(req!) : Array.Empty<CardView?>(),
        };
    }

    private static List<CardView?> ChoiceCardViews(InputRequest req)
    {
        var views = new List<CardView?>();
        switch (req.Type)
        {
            case InputType.SelectEffect:
                foreach (CardEffect ce in req.EffectOptions ?? new List<CardEffect>())
                    views.Add(ce.card != null ? CardView.Of(ce.card, ce.card.columnIndex >= 0) : null);
                break;
            case InputType.SelectChoice:
                foreach (string _ in req.StringOptions ?? new List<string>()) views.Add(null);
                break;
            default:
                bool asEnemy = req.ShowCardsAsEnemies || req.Type == InputType.SelectEnemy;
                foreach (Card c in req.CardOptions ?? new List<Card>()) views.Add(CardView.Of(c, asEnemy));
                break;
        }
        return views;
    }

    /// <summary>"Column 3: Gothmog the Burning (if survives: …) (if dies: …)" — the strike
    /// preview. Built at capture time from live card fields, like every other string here.</summary>
    private static string BuildStrikePreview(int col, Card? front)
    {
        if (front == null) return $"Column {col + 1}: empty";
        if (!front.revealed) return $"Column {col + 1}: a face-down card";
        var parts = new List<string> { $"Column {col + 1}: {front.name} (HP {front.currentHealth}/{front.maxHealth})" };
        if (!string.IsNullOrWhiteSpace(front.survivorEffect?.description))
            parts.Add($"if it survives: {front.survivorEffect!.description.Trim()}");
        if (!string.IsNullOrWhiteSpace(front.deathEffect?.description))
            parts.Add($"if it dies: {front.deathEffect!.description.Trim()}");
        return string.Join("  /  ", parts);
    }
}
