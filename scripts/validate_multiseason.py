"""
MULTI-SEASON WALK-FORWARD VALIDATION — de-noise the one-season result.

epa_backtest.py tested a single split (2024 fit -> 2025 test). ~200 games is
noisy: a 2-point gap is ~4 games. This runs the same honest discipline across
several consecutive splits and averages the honest TEST accuracy, so the
model ranking survives (or doesn't) season-to-season variance.

For each consecutive pair (year N fit -> year N+1 blind test) it fits
weights/hfa on N and applies them untouched to N+1, for four models:

  POINTS  off = pts/g, def = pts allowed/g            (shipped control)
  EPA     off = off EPA/play, def = -def EPA/play      (needs pbp)
  MARGIN  single net-ppg rating (raw, no SoS)
  SRS     net-ppg adjusted for strength of schedule    (iterative, free)

All ratings are season-to-date, prior-weeks-only (MIN_WEEK=5). Results and
the Vegas-favorite baseline come from nflverse games.csv.

Run:  .venv/bin/python scripts/validate_multiseason.py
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
SEASONS = [2021, 2022, 2023, 2024, 2025]     # fit N -> test N+1 for each pair
MIN_WEEK = 5
W_GRID = [i / 20 for i in range(21)]
HFA_GRID = (0.0, 0.1, 0.2, 0.3, 0.4)


# ---------------------------------------------------------------- data ------
def load_games_all():
    raw = urllib.request.urlopen(GAMES_URL, timeout=60, context=_SSL_CTX).read().decode()
    by_season: dict = {}
    for r in csv.DictReader(io.StringIO(raw)):
        if r["game_type"] != "REG" or not r.get("home_score"):
            continue
        s = int(r["season"])
        if s not in SEASONS:
            continue
        by_season.setdefault(s, []).append({
            "week": int(r["week"]), "home": r["home_team"], "away": r["away_team"],
            "hs": int(float(r["home_score"])), "as": int(float(r["away_score"])),
            "fav_home": (float(r["spread_line"]) > 0) if r.get("spread_line") else None})
    return by_season


def load_epa():
    import nflreadpy as nfl
    import polars as pl
    pbp = nfl.load_pbp(seasons=list(SEASONS))
    scrim = pbp.filter(
        (pl.col("season_type") == "REG")
        & (pl.col("play_type").is_in(["pass", "run"]))
        & pl.col("epa").is_not_null()
        & pl.col("posteam").is_not_null() & pl.col("defteam").is_not_null()
    ).select(["season", "week", "posteam", "defteam", "epa"])
    off = scrim.group_by(["season", "posteam", "week"]).agg(
        pl.col("epa").sum().alias("s"), pl.len().alias("n"))
    dfn = scrim.group_by(["season", "defteam", "week"]).agg(
        pl.col("epa").sum().alias("s"), pl.len().alias("n"))
    out: dict = {}
    for r in off.iter_rows(named=True):
        e = out.setdefault((r["season"], r["posteam"], r["week"]),
                           {"os": 0.0, "on": 0, "ds": 0.0, "dn": 0})
        e["os"], e["on"] = r["s"], r["n"]
    for r in dfn.iter_rows(named=True):
        e = out.setdefault((r["season"], r["defteam"], r["week"]),
                           {"os": 0.0, "on": 0, "ds": 0.0, "dn": 0})
        e["ds"], e["dn"] = r["s"], r["n"]
    return out


# --------------------------------------------------------- snapshot builders
# Each returns: week -> {team: (off_rating, def_rating)} using prior weeks only
# (higher = better for both). MARGIN/SRS use one rating in both slots so w_off
# is degenerate for them (any weight == same rating).
def snap_points(games):
    pf, pa, n, snap = {}, {}, {}, {}
    for wk in range(1, 19):
        snap[wk] = {t: (pf[t] / n[t], -pa[t] / n[t]) for t in n} if n else {}
        for g in (x for x in games if x["week"] == wk):
            for t, f, a in ((g["home"], g["hs"], g["as"]), (g["away"], g["as"], g["hs"])):
                pf[t] = pf.get(t, 0) + f; pa[t] = pa.get(t, 0) + a; n[t] = n.get(t, 0) + 1
    return snap


def snap_epa(games, season, epa):
    os_, on_, ds_, dn_, snap = {}, {}, {}, {}, {}
    for wk in range(1, 19):
        snap[wk] = {t: (os_[t] / on_[t], -(ds_[t] / dn_[t]))
                    for t in on_ if on_[t] and dn_.get(t)} if on_ else {}
        for g in (x for x in games if x["week"] == wk):
            for t in (g["home"], g["away"]):
                e = epa.get((season, t, wk))
                if not e:
                    continue
                os_[t] = os_.get(t, 0.0) + e["os"]; on_[t] = on_.get(t, 0) + e["on"]
                ds_[t] = ds_.get(t, 0.0) + e["ds"]; dn_[t] = dn_.get(t, 0) + e["dn"]
    return snap


def snap_margin(games):
    net, n, snap = {}, {}, {}
    for wk in range(1, 19):
        snap[wk] = {t: (net[t] / n[t], net[t] / n[t]) for t in n} if n else {}
        for g in (x for x in games if x["week"] == wk):
            for t, d in ((g["home"], g["hs"] - g["as"]), (g["away"], g["as"] - g["hs"])):
                net[t] = net.get(t, 0) + d; n[t] = n.get(t, 0) + 1
    return snap


def snap_srs(games):
    """Opponent-adjusted net margin (SRS): rating = avg_margin + avg_opp_rating,
    solved iteratively each week over prior games only."""
    played, snap = [], {}          # played: list of (team, opp, margin)
    for wk in range(1, 19):
        teams = {t for (t, _, _) in played}
        if teams:
            mov = {t: statistics.mean([m for (a, _, m) in played if a == t]) for t in teams}
            opps = {t: [o for (a, o, _) in played if a == t] for t in teams}
            rating = dict(mov)
            for _ in range(20):     # converges fast for 32 teams
                nxt = {}
                for t in teams:
                    sos = statistics.mean([rating.get(o, 0.0) for o in opps[t]]) if opps[t] else 0.0
                    nxt[t] = mov[t] + sos
                if max(abs(nxt[t] - rating[t]) for t in teams) < 1e-6:
                    rating = nxt; break
                rating = nxt
            snap[wk] = {t: (rating[t], rating[t]) for t in teams}
        else:
            snap[wk] = {}
        for g in (x for x in games if x["week"] == wk):
            played.append((g["home"], g["away"], g["hs"] - g["as"]))
            played.append((g["away"], g["home"], g["as"] - g["hs"]))
    return snap


# --------------------------------------------------------------- scoring ----
def z(values):
    m, sd = statistics.mean(values), statistics.pstdev(values) or 1.0
    return lambda v: (v - m) / sd


def walk(games, snap, w_off, hfa):
    out = []
    for wk in range(MIN_WEEK, 19):
        ratings = snap[wk]
        if not ratings:
            continue
        offs = {t: o for t, (o, _) in ratings.items()}
        defs = {t: d for t, (_, d) in ratings.items()}
        zo, zd = z(list(offs.values())), z(list(defs.values()))
        r = lambda t: w_off * zo(offs[t]) + (1 - w_off) * zd(defs[t])
        for g in (x for x in games if x["week"] == wk):
            if g["home"] not in ratings or g["away"] not in ratings:
                continue
            out.append(((r(g["home"]) - r(g["away"]) + hfa) > 0, g["hs"] > g["as"]))
    return out


def acc(preds):
    return round(100 * sum(p == a for p, a in preds) / len(preds), 1) if preds else 0.0


def sweep(games, snap):
    best = None
    for w in W_GRID:
        for hfa in HFA_GRID:
            a = acc(walk(games, snap, w, hfa))
            if best is None or a > best[0]:
                best = (a, w, hfa)
    return best


def build_snap(model, games, season, epa):
    if model == "POINTS":
        return snap_points(games)
    if model == "EPA":
        return snap_epa(games, season, epa)
    if model == "MARGIN":
        return snap_margin(games)
    if model == "SRS":
        return snap_srs(games)


# ----------------------------------------------------------------- main -----
if __name__ == "__main__":
    print("Loading games.csv ...")
    G = load_games_all()
    print("Loading play-by-play EPA (nflverse pbp, several seasons)...")
    epa = load_epa()

    models = ["POINTS", "EPA", "MARGIN", "SRS"]
    pairs = [(SEASONS[i], SEASONS[i + 1]) for i in range(len(SEASONS) - 1)]
    honest = {m: [] for m in models}
    vegas_by_year = {}

    header = "fit->test    " + "  ".join(f"{m:>7}" for m in models) + "    Vegas"
    print("\n" + header)
    print("-" * len(header))
    for fit_y, test_y in pairs:
        row = []
        for m in models:
            fs = build_snap(m, G[fit_y], fit_y, epa)
            ts = build_snap(m, G[test_y], test_y, epa)
            _, w, hfa = sweep(G[fit_y], fs)
            h = acc(walk(G[test_y], ts, w, hfa))
            honest[m].append(h)
            row.append(h)
        veg = acc([(g["fav_home"], g["hs"] > g["as"]) for g in G[test_y]
                   if g["week"] >= MIN_WEEK and g["fav_home"] is not None])
        vegas_by_year[test_y] = veg
        print(f"{fit_y}->{test_y}    " + "  ".join(f"{v:6.1f}%" for v in row)
              + f"    {veg:5.1f}%")

    print("-" * len(header))
    avg = {m: round(statistics.mean(honest[m]), 1) for m in models}
    veg_avg = round(statistics.mean(vegas_by_year.values()), 1)
    print("AVERAGE      " + "  ".join(f"{avg[m]:6.1f}%" for m in models)
          + f"    {veg_avg:5.1f}%")
    print("\nHonest rule: only these blind TEST numbers may be shown as accuracy.")
