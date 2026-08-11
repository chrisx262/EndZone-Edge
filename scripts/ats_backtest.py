"""
AGAINST-THE-SPREAD (ATS) BACKTEST — does the model beat the number, not just
pick winners? Moneyline accuracy (~64%) says nothing about betting profit; ATS
break-even at -110 juice is 52.4%. This tests, honestly, whether our best model
(MARGIN) has any edge vs the CLOSING spread.

Method (fit year N -> blind test N+1, prior-only rolling, MIN_WEEK=5):
  1. MARGIN rating = net point differential / g, season-to-date (prior weeks).
  2. On the FIT season, least-squares fit  actual_margin = a*rating_diff + b
     (converts ratings to a predicted point spread; b absorbs home edge).
  3. On the TEST season, predicted_margin = a*rating_diff + b. We bet the HOME
     side if predicted_margin > market spread_line (we think home beats the
     number), else the AWAY side.
  4. Grade real covers:  home covers iff (home_score-away_score) > spread_line
     (positive spread_line = home favored, verified). Ties = push (excluded).

Reports ATS win% vs the 52.4% break-even and ROI at -110, plus win% bucketed by
how far our number disagrees with the market (edge) — models with any signal
show it on their biggest disagreements. Closing lines are the hardest to beat;
this is a conservative test.

Run:  .venv/bin/python scripts/ats_backtest.py
"""

import csv
import io
import ssl
import statistics
import urllib.request

try:
    import certifi
    _SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    _SSL_CTX = None

GAMES_URL = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"
SEASONS = [2021, 2022, 2023, 2024, 2025]
MIN_WEEK = 5
BREAKEVEN = 52.4          # % needed to profit at standard -110 juice


def load_games_all():
    raw = urllib.request.urlopen(GAMES_URL, timeout=60, context=_SSL_CTX).read().decode()
    by: dict = {}
    for r in csv.DictReader(io.StringIO(raw)):
        if r["game_type"] != "REG" or not r.get("home_score") or not r.get("spread_line"):
            continue
        s = int(r["season"])
        if s not in SEASONS:
            continue
        by.setdefault(s, []).append({
            "week": int(r["week"]), "home": r["home_team"], "away": r["away_team"],
            "hs": int(float(r["home_score"])), "as": int(float(r["away_score"])),
            "spread": float(r["spread_line"])})
    return by


def snap_margin(games):
    net, n, snap = {}, {}, {}
    for wk in range(1, 19):
        snap[wk] = {t: net[t] / n[t] for t in n} if n else {}
        for g in (x for x in games if x["week"] == wk):
            for t, d in ((g["home"], g["hs"] - g["as"]), (g["away"], g["as"] - g["hs"])):
                net[t] = net.get(t, 0) + d; n[t] = n.get(t, 0) + 1
    return snap


def samples(games, snap):
    """(rating_diff, actual_margin, spread) for rated games from MIN_WEEK on."""
    out = []
    for wk in range(MIN_WEEK, 19):
        rt = snap[wk]
        for g in (x for x in games if x["week"] == wk):
            if g["home"] in rt and g["away"] in rt:
                out.append((rt[g["home"]] - rt[g["away"]], g["hs"] - g["as"], g["spread"]))
    return out


def ols(xy):
    xs = [x for x, _, _ in xy]; ys = [y for _, y, _ in xy]
    mx, my = statistics.mean(xs), statistics.mean(ys)
    var = sum((x - mx) ** 2 for x in xs) or 1.0
    a = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var
    return a, my - a * mx


def grade(bets):
    """bets: list of (edge, our_side_covered_bool_or_None). None = push."""
    w = sum(1 for e, c in bets if c is True)
    l = sum(1 for e, c in bets if c is False)
    p = sum(1 for e, c in bets if c is None)
    pct = round(100 * w / (w + l), 1) if (w + l) else 0.0
    roi = round(100 * (0.909 * w - l) / (w + l), 1) if (w + l) else 0.0
    return w, l, p, pct, roi


if __name__ == "__main__":
    print("Loading games.csv (with closing spreads)...")
    G = load_games_all()
    pairs = [(SEASONS[i], SEASONS[i + 1]) for i in range(len(SEASONS) - 1)]

    pool = []                 # (edge, covered) across all test seasons
    home_bl, fav_bl = [], []  # naive baselines

    hdr = "fit->test    ATS W-L-P     ATS%    ROI@-110    (break-even 52.4%)"
    print("\n" + hdr + "\n" + "-" * len(hdr))
    for fit_y, test_y in pairs:
        a, b = ols(samples(G[fit_y], snap_margin(G[fit_y])))
        bets = []
        for rdiff, margin, spread in samples(G[test_y], snap_margin(G[test_y])):
            pred = a * rdiff + b
            cover = margin - spread                      # >0 home covered, <0 away, 0 push
            if cover == 0:
                bets.append((pred - spread, None)); continue
            bet_home = pred > spread
            home_covered = cover > 0
            bets.append((pred - spread, bet_home == home_covered))
            # baselines
            home_bl.append((0, home_covered))
            fav_bl.append((0, (spread > 0) == home_covered))   # always bet the favorite
        pool += bets
        w, l, p, pct, roi = grade(bets)
        flag = "  <- beats break-even" if pct > BREAKEVEN else ""
        print(f"{fit_y}->{test_y}    {w:3d}-{l:3d}-{p:<2d}    {pct:5.1f}%    {roi:+6.1f}%{flag}")

    print("-" * len(hdr))
    w, l, p, pct, roi = grade(pool)
    print(f"POOLED       {w:3d}-{l:3d}-{p:<2d}    {pct:5.1f}%    {roi:+6.1f}%")

    print("\n=== ATS% by how far our number disagrees with the market (edge) ===")
    graded = [(abs(e), c) for e, c in pool if c is not None]
    graded.sort()
    q = len(graded) // 4
    for i, name in enumerate(["smallest edge", "small", "large", "largest edge"]):
        chunk = graded[i * q:(i + 1) * q] if i < 3 else graded[i * q:]
        cw = sum(1 for _, c in chunk if c)
        print(f"  {name:14} n={len(chunk):3d}   ATS {round(100*cw/len(chunk),1) if chunk else 0:.1f}%   "
              f"(edge {chunk[0][0]:.1f}-{chunk[-1][0]:.1f} pts)")

    _, _, _, hp, _ = grade(home_bl)
    _, _, _, fp, _ = grade(fav_bl)
    print(f"\nNaive baselines (pooled):  always bet HOME {hp:.1f}%   always bet FAVORITE {fp:.1f}%")
    print("Break-even at -110 is 52.4%. Beating the CLOSING line long-term is near-impossible;")
    print("anything ~50% here means no spread edge — the model's lane is winners, not ATS.")
