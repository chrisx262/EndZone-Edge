"""
QB + RB EPA BACKTEST — does adding the running back's EPA to the QB's move the
needle on predicting straight-up winners?

Same honest discipline as the other harnesses (fit year N -> blind test N+1,
prior-games-only rolling stats, MIN_WEEK=5). Offense is built from position
EPA that follows the PLAYER (cross-season rolling), so a starter change shows up:

  QB rating = starting passer's rolling EPA / dropback   (prior games only)
  RB rating = lead rusher's  rolling EPA / carry         (prior games only)
  players below the min-volume threshold fall back to that week's league mean.

Models (all share DEFENSE = points allowed / g, season-to-date):
  QB      offense = QB rating only            (a = 1.0)
  RB      offense = RB rating only            (a = 0.0)
  QB+RB   offense = a*z(QB) + (1-a)*z(RB)     (a swept)
Plus POINTS (shipped control), MARGIN (simple winner), and the Vegas baseline.

Run:  .venv/bin/python scripts/qb_rb_epa_backtest.py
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
MIN_DB = 150            # prior dropbacks before a QB gets a real rating
MIN_CAR = 100           # prior carries before an RB gets a real rating
W_GRID = [i / 20 for i in range(21)]
A_GRID = [i / 10 for i in range(11)]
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


def load_pos_pergame():
    """(game_id, team) -> dict with QB (dropback) and RB (rush) EPA sums/counts
    and the lead player id for each position."""
    import nflreadpy as nfl
    import polars as pl
    pbp = nfl.load_pbp(seasons=list(SEASONS)).filter(pl.col("season_type") == "REG")

    qb = (pbp.filter((pl.col("qb_dropback") == 1) & pl.col("epa").is_not_null()
                     & pl.col("posteam").is_not_null())
             .group_by(["game_id", "posteam"])
             .agg(pl.col("epa").sum().alias("epa"), pl.len().alias("n")))
    passer = (pbp.filter(pl.col("passer_player_id").is_not_null()
                         & pl.col("posteam").is_not_null())
                 .group_by(["game_id", "posteam", "passer_player_id"]).agg(pl.len().alias("c"))
                 .sort("c", descending=True).group_by(["game_id", "posteam"]).first())

    rb = (pbp.filter((pl.col("play_type") == "run") & pl.col("epa").is_not_null()
                     & pl.col("rusher_player_id").is_not_null() & pl.col("posteam").is_not_null())
             .group_by(["game_id", "posteam"])
             .agg(pl.col("epa").sum().alias("epa"), pl.len().alias("n")))
    rusher = (pbp.filter(pl.col("rusher_player_id").is_not_null()
                         & pl.col("posteam").is_not_null())
                 .group_by(["game_id", "posteam", "rusher_player_id"]).agg(pl.len().alias("c"))
                 .sort("c", descending=True).group_by(["game_id", "posteam"]).first())

    out: dict = {}
    def cell(k):
        return out.setdefault(k, {"qb_epa": 0.0, "qb_n": 0, "qb": None,
                                  "rb_epa": 0.0, "rb_n": 0, "rb": None})
    for r in qb.iter_rows(named=True):
        c = cell((r["game_id"], r["posteam"])); c["qb_epa"], c["qb_n"] = r["epa"], r["n"]
    for r in passer.iter_rows(named=True):
        cell((r["game_id"], r["posteam"]))["qb"] = r["passer_player_id"]
    for r in rb.iter_rows(named=True):
        c = cell((r["game_id"], r["posteam"])); c["rb_epa"], c["rb_n"] = r["epa"], r["n"]
    for r in rusher.iter_rows(named=True):
        cell((r["game_id"], r["posteam"]))["rb"] = r["rusher_player_id"]
    return out


def build_pregame(G, pos):
    """qb_pre / rb_pre keyed (game_id, team) = lead player's rolling EPA/play
    from ALL prior games, or None if under the volume threshold."""
    qcum, rcum = {}, {}          # player_id -> [epa_sum, n]
    qb_pre, rb_pre = {}, {}
    for season in SEASONS:
        for g in sorted(G[season], key=lambda x: x["week"]):
            for team in (g["home"], g["away"]):
                info = pos.get((g["game_id"], team))
                q = qcum.get(info["qb"]) if info else None
                r = rcum.get(info["rb"]) if info else None
                qb_pre[(g["game_id"], team)] = (q[0] / q[1]) if (q and q[1] >= MIN_DB) else None
                rb_pre[(g["game_id"], team)] = (r[0] / r[1]) if (r and r[1] >= MIN_CAR) else None
            for team in (g["home"], g["away"]):        # update AFTER (prior-only)
                info = pos.get((g["game_id"], team))
                if not info:
                    continue
                if info["qb"]:
                    c = qcum.setdefault(info["qb"], [0.0, 0]); c[0] += info["qb_epa"]; c[1] += info["qb_n"]
                if info["rb"]:
                    c = rcum.setdefault(info["rb"], [0.0, 0]); c[0] += info["rb_epa"]; c[1] += info["rb_n"]
    return qb_pre, rb_pre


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


def snap_qbrb(games, qb_pre, rb_pre):
    """week -> {team: (qb, rb, def)}; qb/rb None-filled with that week's mean."""
    pa, n, snap = {}, {}, {}
    for wk in range(1, 19):
        wg = [x for x in games if x["week"] == wk]
        rows = {}
        if n:
            for g in wg:
                for t in (g["home"], g["away"]):
                    if t in n:
                        rows[t] = [qb_pre.get((g["game_id"], t)),
                                   rb_pre.get((g["game_id"], t)), -pa[t] / n[t]]
            qm = statistics.mean([r[0] for r in rows.values() if r[0] is not None] or [0.0])
            rm = statistics.mean([r[1] for r in rows.values() if r[1] is not None] or [0.0])
            snap[wk] = {t: (r[0] if r[0] is not None else qm,
                            r[1] if r[1] is not None else rm, r[2]) for t, r in rows.items()}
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


def walk_od(games, snap, w_off, hfa):
    """For (off, def) snapshots — POINTS / MARGIN."""
    out = []
    for wk in range(MIN_WEEK, 19):
        rt = snap[wk]
        if not rt:
            continue
        zo, zd = z([o for o, _ in rt.values()]), z([d for _, d in rt.values()])
        r = lambda t: w_off * zo(rt[t][0]) + (1 - w_off) * zd(rt[t][1])
        for g in (x for x in games if x["week"] == wk):
            if g["home"] in rt and g["away"] in rt:
                out.append((r(g["home"]) - r(g["away"]) + hfa > 0, g["hs"] > g["as"]))
    return out


def walk_blend(games, snap, a, w_off, hfa):
    """offense = a*z(QB) + (1-a)*z(RB); rating = w_off*offense + (1-w_off)*z(def)."""
    out = []
    for wk in range(MIN_WEEK, 19):
        rt = snap[wk]
        if not rt:
            continue
        zq = z([v[0] for v in rt.values()])
        zr = z([v[1] for v in rt.values()])
        zd = z([v[2] for v in rt.values()])
        def rate(t):
            off = a * zq(rt[t][0]) + (1 - a) * zr(rt[t][1])
            return w_off * off + (1 - w_off) * zd(rt[t][2])
        for g in (x for x in games if x["week"] == wk):
            if g["home"] in rt and g["away"] in rt:
                out.append((rate(g["home"]) - rate(g["away"]) + hfa > 0, g["hs"] > g["as"]))
    return out


def acc(rows):
    return round(100 * sum(p == a for p, a in rows) / len(rows), 1) if rows else 0.0


def sweep_od(games, snap):
    best = None
    for w in W_GRID:
        for hfa in HFA_GRID:
            a = acc(walk_od(games, snap, w, hfa))
            if best is None or a > best[0]:
                best = (a, w, hfa)
    return best


def sweep_blend(games, snap, a_values):
    best = None
    for a in a_values:
        for w in W_GRID:
            for hfa in HFA_GRID:
                ac = acc(walk_blend(games, snap, a, w, hfa))
                if best is None or ac > best[0]:
                    best = (ac, a, w, hfa)
    return best


# ----------------------------------------------------------------- main -----
if __name__ == "__main__":
    print("Loading games.csv ...")
    G = load_games_all()
    print("Loading play-by-play + building rolling QB & RB ratings...")
    pos = load_pos_pergame()
    qb_pre, rb_pre = build_pregame(G, pos)

    pairs = [(SEASONS[i], SEASONS[i + 1]) for i in range(len(SEASONS) - 1)]
    keys = ["POINTS", "MARGIN", "QB", "RB", "QB+RB"]
    honest = {k: [] for k in keys}
    vegas = []

    hdr = "fit->test    POINTS   MARGIN       QB       RB    QB+RB    Vegas"
    print("\n" + hdr + "\n" + "-" * len(hdr))
    for fit_y, test_y in pairs:
        row = {}
        for name, snapper in (("POINTS", snap_points), ("MARGIN", snap_margin)):
            _, w, hfa = sweep_od(G[fit_y], snapper(G[fit_y]))
            row[name] = acc(walk_od(G[test_y], snapper(G[test_y]), w, hfa))
        sf, st = snap_qbrb(G[fit_y], qb_pre, rb_pre), snap_qbrb(G[test_y], qb_pre, rb_pre)
        _, _, w, hfa = sweep_blend(G[fit_y], sf, [1.0])            # QB only
        row["QB"] = acc(walk_blend(G[test_y], st, 1.0, w, hfa))
        _, _, w, hfa = sweep_blend(G[fit_y], sf, [0.0])            # RB only
        row["RB"] = acc(walk_blend(G[test_y], st, 0.0, w, hfa))
        _, a, w, hfa = sweep_blend(G[fit_y], sf, A_GRID)          # QB+RB blend
        row["QB+RB"] = acc(walk_blend(G[test_y], st, a, w, hfa))
        veg = acc([(g["fav_home"], g["hs"] > g["as"]) for g in G[test_y]
                   if g["week"] >= MIN_WEEK and g["fav_home"] is not None])
        for k in keys:
            honest[k].append(row[k])
        vegas.append(veg)
        print(f"{fit_y}->{test_y}    {row['POINTS']:5.1f}%   {row['MARGIN']:5.1f}%   "
              f"{row['QB']:5.1f}%   {row['RB']:5.1f}%   {row['QB+RB']:5.1f}%   {veg:5.1f}%")

    print("-" * len(hdr))
    a = {k: round(statistics.mean(honest[k]), 1) for k in keys}
    print(f"AVERAGE      {a['POINTS']:5.1f}%   {a['MARGIN']:5.1f}%   {a['QB']:5.1f}%   "
          f"{a['RB']:5.1f}%   {a['QB+RB']:5.1f}%   {round(statistics.mean(vegas),1):5.1f}%")
    print("\nHonest rule: only these blind TEST numbers may be shown as accuracy.")
