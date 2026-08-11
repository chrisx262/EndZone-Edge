"""
QB-EPA BACKTEST — does the STARTING QUARTERBACK's EPA predict wins, and does
it help most exactly when a backup is forced to start (the injury lever)?

Team EPA already lost to a simple margin model (see validate_multiseason.py).
QB EPA is different: it follows the *quarterback*, not the team. When a starter
is hurt and a backup plays, a QB-anchored rating drops automatically — which is
the injury signal Vegas prices and none of our team models have.

Method (same honest discipline as the other harnesses):
  * Per game, each team's OFFENSE rating = its STARTING QB's rolling EPA per
    dropback, accumulated across ALL prior games (cross-season, so Week 1 isn't
    blind), prior games only. Starter = the passer with the most attempts in
    that game (known pregame from inactives — identity, not outcome, so no leak).
    QBs with < MIN_DB prior dropbacks fall back to that week's league mean.
  * DEFENSE rating = points allowed per game, season-to-date (prior weeks).
  * FIT weights/hfa on year N, TEST blind on year N+1. MIN_WEEK=5.

Compared against POINTS (shipped control) and MARGIN (the simple winner), plus:
  * DIRECT: pick the team with the better starting-QB rating (no fit, no
    defense) — the purest "QB EPA -> wins" signal.
  * BACKUP SPLIT: accuracy on games where a team started a NON-modal QB
    (its backup) — POINTS vs QB. The injury-lever test.

Run:  .venv/bin/python scripts/qb_epa_backtest.py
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
MIN_DB = 150                      # prior dropbacks before a QB gets a real rating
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
            "game_id": r["game_id"], "week": int(r["week"]),
            "home": r["home_team"], "away": r["away_team"],
            "hs": int(float(r["home_score"])), "as": int(float(r["away_score"])),
            "fav_home": (float(r["spread_line"]) > 0) if r.get("spread_line") else None})
    return by_season


def load_qb_pergame():
    """(game_id, team) -> {'epa': dropback_epa_sum, 'n': dropbacks, 'qb': starter_id}."""
    import nflreadpy as nfl
    import polars as pl
    pbp = nfl.load_pbp(seasons=list(SEASONS)).filter(pl.col("season_type") == "REG")

    # dropback EPA per team-game
    db = (pbp.filter((pl.col("qb_dropback") == 1) & pl.col("epa").is_not_null()
                     & pl.col("posteam").is_not_null())
             .group_by(["game_id", "posteam"])
             .agg(pl.col("epa").sum().alias("epa"), pl.len().alias("n")))
    # primary passer per team-game = most pass attempts
    pas = (pbp.filter(pl.col("passer_player_id").is_not_null()
                      & pl.col("posteam").is_not_null())
              .group_by(["game_id", "posteam", "passer_player_id"])
              .agg(pl.len().alias("att"))
              .sort("att", descending=True)
              .group_by(["game_id", "posteam"]).first())

    out: dict = {}
    for r in db.iter_rows(named=True):
        out[(r["game_id"], r["posteam"])] = {"epa": r["epa"], "n": r["n"], "qb": None}
    for r in pas.iter_rows(named=True):
        e = out.get((r["game_id"], r["posteam"]))
        if e:
            e["qb"] = r["passer_player_id"]
    return out


def build_qb_pregame(G, qb_pg):
    """Chronological pass: qb_pregame[(game_id, team)] = starter's rolling
    EPA/dropback from ALL prior games, or None if < MIN_DB prior. Also returns
    starter id per (game_id, team) and each team's modal (usual) starter per
    season, for the backup split."""
    cum: dict = {}                                   # qb_id -> [epa_sum, n]
    pregame: dict = {}
    starter: dict = {}
    starts: dict = {}                                # (season, team) -> {qb: count}
    for season in SEASONS:
        for g in sorted(G[season], key=lambda x: x["week"]):
            for team in (g["home"], g["away"]):
                info = qb_pg.get((g["game_id"], team))
                qb = info["qb"] if info else None
                starter[(g["game_id"], team)] = qb
                starts.setdefault((season, team), {})
                if qb:
                    starts[(season, team)][qb] = starts[(season, team)].get(qb, 0) + 1
                c = cum.get(qb)
                pregame[(g["game_id"], team)] = (c[0] / c[1]) if (c and c[1] >= MIN_DB) else None
            # update AFTER recording pregame ratings (prior-only)
            for team in (g["home"], g["away"]):
                info = qb_pg.get((g["game_id"], team))
                if info and info["qb"]:
                    c = cum.setdefault(info["qb"], [0.0, 0])
                    c[0] += info["epa"]; c[1] += info["n"]
    modal = {k: max(v, key=v.get) for k, v in starts.items() if v}
    return pregame, starter, modal


# --------------------------------------------------------- snapshot builders
def snap_points(games):
    pf, pa, n, snap = {}, {}, {}, {}
    for wk in range(1, 19):
        snap[wk] = {t: (pf[t] / n[t], -pa[t] / n[t]) for t in n} if n else {}
        for g in (x for x in games if x["week"] == wk):
            for t, f, a in ((g["home"], g["hs"], g["as"]), (g["away"], g["as"], g["hs"])):
                pf[t] = pf.get(t, 0) + f; pa[t] = pa.get(t, 0) + a; n[t] = n.get(t, 0) + 1
    return snap


def snap_margin(games):
    net, n, snap = {}, {}, {}
    for wk in range(1, 19):
        snap[wk] = {t: (net[t] / n[t], net[t] / n[t]) for t in n} if n else {}
        for g in (x for x in games if x["week"] == wk):
            for t, d in ((g["home"], g["hs"] - g["as"]), (g["away"], g["as"] - g["hs"])):
                net[t] = net.get(t, 0) + d; n[t] = n.get(t, 0) + 1
    return snap


def snap_qb(games, qb_pregame):
    """Offense = starting-QB rolling EPA (cross-season prior, league-mean
    fallback), defense = points allowed season-to-date (prior weeks)."""
    pa, n, snap = {}, {}, {}
    for wk in range(1, 19):
        wg = [x for x in games if x["week"] == wk]
        base = {}
        if n:
            for g in wg:
                for t in (g["home"], g["away"]):
                    if t in n:
                        base[t] = (qb_pregame.get((g["game_id"], t)), -pa[t] / n[t])
            offs = [o for (o, _) in base.values() if o is not None]
            mean_off = statistics.mean(offs) if offs else 0.0
            snap[wk] = {t: (o if o is not None else mean_off, d) for t, (o, d) in base.items()}
        else:
            snap[wk] = {}
        for g in wg:
            for t, a in ((g["home"], g["as"]), (g["away"], g["hs"])):
                pa[t] = pa.get(t, 0) + a; n[t] = n.get(t, 0) + 1
    return snap


# --------------------------------------------------------------- scoring ----
def z(values):
    m, sd = statistics.mean(values), statistics.pstdev(values) or 1.0
    return lambda v: (v - m) / sd


def walk_rows(games, snap, w_off, hfa):
    """Returns [(game_id, pred_home_win, actual_home_win)]."""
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
            out.append((g["game_id"], (r(g["home"]) - r(g["away"]) + hfa) > 0, g["hs"] > g["as"]))
    return out


def acc(rows):
    return round(100 * sum(p == a for _, p, a in rows) / len(rows), 1) if rows else 0.0


def sweep(games, snap):
    best = None
    for w in W_GRID:
        for hfa in HFA_GRID:
            a = acc(walk_rows(games, snap, w, hfa))
            if best is None or a > best[0]:
                best = (a, w, hfa)
    return best


def direct_qb_rows(games, qb_pregame):
    """Pure QB signal: pick the team whose starting QB has the higher rolling
    rating (home edge tie-break). Skips games where a rating is missing."""
    out = []
    for g in games:
        if g["week"] < MIN_WEEK:
            continue
        ho = qb_pregame.get((g["game_id"], g["home"]))
        ao = qb_pregame.get((g["game_id"], g["away"]))
        if ho is None or ao is None:
            continue
        out.append((g["game_id"], ho >= ao, g["hs"] > g["as"]))
    return out


# ----------------------------------------------------------------- main -----
if __name__ == "__main__":
    print("Loading games.csv ...")
    G = load_games_all()
    print("Loading play-by-play + building rolling QB ratings (cross-season)...")
    qb_pg = load_qb_pergame()
    qb_pregame, starter, modal = build_qb_pregame(G, qb_pg)

    pairs = [(SEASONS[i], SEASONS[i + 1]) for i in range(len(SEASONS) - 1)]
    honest = {m: [] for m in ["POINTS", "MARGIN", "QB", "DIRECT"]}
    vegas = []
    bk_pts, bk_qb = [], []          # backup-start games, pooled across test years

    hdr = "fit->test    POINTS   MARGIN       QB   DIRECT    Vegas"
    print("\n" + hdr + "\n" + "-" * len(hdr))
    for fit_y, test_y in pairs:
        # fit each model on fit_y, apply blind to test_y
        row = {}
        for name, snapper in (("POINTS", snap_points), ("MARGIN", snap_margin)):
            _, w, hfa = sweep(G[fit_y], snapper(G[fit_y]))
            row[name] = acc(walk_rows(G[test_y], snapper(G[test_y]), w, hfa))
        _, w, hfa = sweep(G[fit_y], snap_qb(G[fit_y], qb_pregame))
        qb_test = snap_qb(G[test_y], qb_pregame)
        qb_rows = walk_rows(G[test_y], qb_test, w, hfa)
        row["QB"] = acc(qb_rows)
        drow = direct_qb_rows(G[test_y], qb_pregame)
        row["DIRECT"] = acc(drow)
        veg = acc([(g["game_id"], g["fav_home"], g["hs"] > g["as"]) for g in G[test_y]
                   if g["week"] >= MIN_WEEK and g["fav_home"] is not None])
        for m in honest:
            honest[m].append(row[m])
        vegas.append(veg)
        print(f"{fit_y}->{test_y}    {row['POINTS']:5.1f}%   {row['MARGIN']:5.1f}%   "
              f"{row['QB']:5.1f}%   {row['DIRECT']:5.1f}%   {veg:5.1f}%")

        # backup split: games in test_y where a team started a non-modal QB
        _, wp, hp = sweep(G[fit_y], snap_points(G[fit_y]))
        pts_rows = {gid: (p, a) for gid, p, a in
                    walk_rows(G[test_y], snap_points(G[test_y]), wp, hp)}
        qb_row_map = {gid: (p, a) for gid, p, a in qb_rows}
        for g in G[test_y]:
            if g["week"] < MIN_WEEK:
                continue
            gid = g["game_id"]
            bh = starter.get((gid, g["home"])) not in (None, modal.get((test_y, g["home"])))
            ba = starter.get((gid, g["away"])) not in (None, modal.get((test_y, g["away"])))
            if bh or ba:
                if gid in pts_rows:
                    bk_pts.append((gid, *pts_rows[gid]))
                if gid in qb_row_map:
                    bk_qb.append((gid, *qb_row_map[gid]))

    print("-" * len(hdr))
    a = {m: round(statistics.mean(honest[m]), 1) for m in honest}
    print(f"AVERAGE      {a['POINTS']:5.1f}%   {a['MARGIN']:5.1f}%   "
          f"{a['QB']:5.1f}%   {a['DIRECT']:5.1f}%   {round(statistics.mean(vegas),1):5.1f}%")

    print(f"\nBACKUP-START GAMES (a team's non-usual QB started), pooled "
          f"{len(bk_pts)} games:")
    print(f"  POINTS {acc(bk_pts):.1f}%   vs   QB {acc(bk_qb):.1f}%   "
          f"<- does QB-EPA help exactly when the starter is out?")
    print("\nHonest rule: only blind TEST numbers may be shown as accuracy.")
