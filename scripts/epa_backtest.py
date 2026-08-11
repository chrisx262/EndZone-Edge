"""
EPA BACKTEST PROTOTYPE — does richer signal beat the points-only model?

Same honest discipline as scripts/honest_backtest.py:
  FIT  weights/hfa on 2024 (weeks 5-18, rolling / prior-weeks-only stats)
  TEST the single best 2024 config on the untouched 2025 season
  SHOW only the 2025 (TEST) number as "accuracy"

It runs THREE models on the identical fit/test split so the comparison is
apples-to-apples (same games, same weeks, same baselines):

  POINTS  offense = pts scored/g, defense = pts allowed/g   (reproduces the
          shipped 59.6% control)
  EPA     offense = mean off EPA/play, defense = -mean def EPA/play allowed
          (play-by-play from nflverse; the higher-ceiling candidate)
  MARGIN  single net-point-differential rating, no off/def split
          (SRS-lite; shows whether splitting off/def even helps)

Results (games/scores/spreads) come from nflverse games.csv exactly like the
shipped harness, so POINTS here == the shipped honest number. Only the EPA
ratings use play-by-play. Prototype only — no app changes.

Run:  .venv/bin/python scripts/epa_backtest.py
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
FIT_SEASON, TEST_SEASON = 2024, 2025
MIN_WEEK = 5
W_GRID = [i / 20 for i in range(21)]
HFA_GRID = (0.0, 0.1, 0.2, 0.3, 0.4)


# ---------------------------------------------------------------- data ------
def load_games(season):
    raw = urllib.request.urlopen(GAMES_URL, timeout=60, context=_SSL_CTX).read().decode()
    rows = [r for r in csv.DictReader(io.StringIO(raw))
            if int(r["season"]) == season and r["game_type"] == "REG"
            and r.get("home_score")]
    return [{"week": int(r["week"]), "home": r["home_team"], "away": r["away_team"],
             "hs": int(float(r["home_score"])), "as": int(float(r["away_score"])),
             "fav_home": (float(r["spread_line"]) > 0) if r.get("spread_line") else None}
            for r in rows]


def load_epa_by_team_week(seasons):
    """(season, team, week) -> {'off_sum','off_n','def_sum','def_n'} from pbp.
    Offense = EPA on your own scrimmage plays; defense = EPA you allowed."""
    import nflreadpy as nfl
    import polars as pl

    pbp = nfl.load_pbp(seasons=list(seasons))
    scrim = pbp.filter(
        (pl.col("season_type") == "REG")
        & (pl.col("play_type").is_in(["pass", "run"]))
        & pl.col("epa").is_not_null()
        & pl.col("posteam").is_not_null()
        & pl.col("defteam").is_not_null()
    ).select(["season", "week", "posteam", "defteam", "epa"])

    off = (scrim.group_by(["season", "posteam", "week"])
                .agg(pl.col("epa").sum().alias("s"), pl.len().alias("n")))
    dfn = (scrim.group_by(["season", "defteam", "week"])
                .agg(pl.col("epa").sum().alias("s"), pl.len().alias("n")))

    out: dict = {}
    for r in off.iter_rows(named=True):
        e = out.setdefault((r["season"], r["posteam"], r["week"]),
                           {"off_sum": 0.0, "off_n": 0, "def_sum": 0.0, "def_n": 0})
        e["off_sum"], e["off_n"] = r["s"], r["n"]
    for r in dfn.iter_rows(named=True):
        e = out.setdefault((r["season"], r["defteam"], r["week"]),
                           {"off_sum": 0.0, "off_n": 0, "def_sum": 0.0, "def_n": 0})
        e["def_sum"], e["def_n"] = r["s"], r["n"]
    return out


# --------------------------------------------------------------- scoring ----
def z(values):
    m, sd = statistics.mean(values), statistics.pstdev(values) or 1.0
    return lambda v: (v - m) / sd


def _walk(games, w_off, hfa, rate_from):
    """Generic week-by-week honest walk. rate_from(state, teams) -> {team: (off,def)}
    where off/def are raw season-to-date figures (higher = better for both).
    Returns [(pred_home_win, actual_home_win)]."""
    out = []
    for wk in range(1, 19):
        week_games = [g for g in games if g["week"] == wk]
        ratings = rate_from(wk) if wk >= MIN_WEEK else None
        if ratings:
            offs = {t: o for t, (o, _) in ratings.items()}
            defs = {t: d for t, (_, d) in ratings.items()}
            zo, zd = z(list(offs.values())), z(list(defs.values()))
            for g in week_games:
                if g["home"] not in ratings or g["away"] not in ratings:
                    continue
                r = lambda t: w_off * zo(offs[t]) + (1 - w_off) * zd(defs[t])
                pred_home = (r(g["home"]) - r(g["away"]) + hfa) > 0
                out.append((pred_home, g["hs"] > g["as"]))
    return out


def _snapshots_points(games):
    """week -> {team: (off_std2date, def_std2date)} using ONLY prior weeks."""
    pf, pa, n = {}, {}, {}
    snap = {}
    for wk in range(1, 19):
        snap[wk] = {t: (pf[t] / n[t], -pa[t] / n[t]) for t in n} if n else {}
        for g in [x for x in games if x["week"] == wk]:
            for t, f, a in ((g["home"], g["hs"], g["as"]), (g["away"], g["as"], g["hs"])):
                pf[t] = pf.get(t, 0) + f
                pa[t] = pa.get(t, 0) + a
                n[t] = n.get(t, 0) + 1
    return snap


def _snapshots_epa(games, season, epa):
    """week -> {team: (offEPA_std2date, -defEPA_allowed_std2date)}, prior weeks only."""
    os_, on_, ds_, dn_ = {}, {}, {}, {}
    snap = {}
    for wk in range(1, 19):
        snap[wk] = {t: (os_[t] / on_[t], -(ds_[t] / dn_[t]))
                    for t in on_ if on_[t] and dn_.get(t)} if on_ else {}
        for g in [x for x in games if x["week"] == wk]:
            for t in (g["home"], g["away"]):
                e = epa.get((season, t, wk))
                if not e:
                    continue
                os_[t] = os_.get(t, 0.0) + e["off_sum"]; on_[t] = on_.get(t, 0) + e["off_n"]
                ds_[t] = ds_.get(t, 0.0) + e["def_sum"]; dn_[t] = dn_.get(t, 0) + e["def_n"]
    return snap


def _snapshots_margin(games):
    """week -> {team: (net_ppg, net_ppg)} — single rating, no off/def split."""
    net, n = {}, {}
    snap = {}
    for wk in range(1, 19):
        snap[wk] = {t: (net[t] / n[t], net[t] / n[t]) for t in n} if n else {}
        for g in [x for x in games if x["week"] == wk]:
            for t, diff in ((g["home"], g["hs"] - g["as"]), (g["away"], g["as"] - g["hs"])):
                net[t] = net.get(t, 0) + diff
                n[t] = n.get(t, 0) + 1
    return snap


def accuracy(preds):
    return round(100 * sum(p == a for p, a in preds) / len(preds), 1) if preds else 0.0


def sweep(games, snap):
    best = None
    for w in W_GRID:
        for hfa in HFA_GRID:
            acc = accuracy(_walk(games, w, hfa, lambda wk: snap[wk]))
            if best is None or acc > best[0]:
                best = (acc, w, hfa)
    return best


# ----------------------------------------------------------------- main -----
def run_model(name, fit_snap, test_snap, fit_games, test_games):
    acc_fit, w, hfa = sweep(fit_games, fit_snap)
    honest = accuracy(_walk(test_games, w, hfa, lambda wk: test_snap[wk]))
    ceiling, _, _ = sweep(test_games, test_snap)
    print(f"  {name:7} FIT {acc_fit:5.1f}%  ->  TEST {honest:5.1f}%   "
          f"(w_off={w:.2f} hfa={hfa} | trap ceiling {ceiling:.1f}%)")
    return honest


if __name__ == "__main__":
    print("Loading games.csv (both seasons)...")
    fit_g, test_g = load_games(FIT_SEASON), load_games(TEST_SEASON)

    print("Loading play-by-play EPA (nflverse pbp, ~2 seasons)... this takes a moment")
    epa = load_epa_by_team_week([FIT_SEASON, TEST_SEASON])

    # baselines
    home = accuracy([(True, g["hs"] > g["as"]) for g in test_g if g["week"] >= MIN_WEEK])
    vegas = accuracy([(g["fav_home"], g["hs"] > g["as"]) for g in test_g
                      if g["week"] >= MIN_WEEK and g["fav_home"] is not None])

    print(f"\n=== {FIT_SEASON} fit  ->  {TEST_SEASON} honest test "
          f"(weeks {MIN_WEEK}-18) ===\n")
    run_model("POINTS", _snapshots_points(fit_g), _snapshots_points(test_g), fit_g, test_g)
    run_model("EPA", _snapshots_epa(fit_g, FIT_SEASON, epa),
              _snapshots_epa(test_g, TEST_SEASON, epa), fit_g, test_g)
    run_model("MARGIN", _snapshots_margin(fit_g), _snapshots_margin(test_g), fit_g, test_g)

    print(f"\n  {'BASE':7} always-home {home:.1f}%   |   Vegas favorite {vegas:.1f}%")
    print("\nHonest rule: only the TEST column may ever be shown as accuracy.")
