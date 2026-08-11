"""
QB-AVAILABILITY PROBE (v2) — the 1-session de-risk test for Path 2.

v1 lesson: downgrading for a QB-out genuinely helped ON the games it fires
(QB-INJ 65.8% vs 58.2% on QB-out games), but replacing the base model with QB
EPA loses overall because QB EPA is a weak base. Correct architecture: keep the
strong simple base (MARGIN) and apply the QB-out penalty as an ADJUSTMENT.

This tests exactly that, honestly (fit year N -> blind test N+1, prior-only,
MIN_WEEK=5):
  MARGIN       team rating = net point differential / g (season-to-date)
  MARGIN+INJ   same, minus a POINTS penalty for a team whose established
               starter (QB1) is Out/Doubtful on the pregame injury report
The penalty (points) and home edge are swept on the FIT season only.

QB1 = the passer with the most cumulative dropbacks for that team entering the
game (prior only). Injury = load_injuries report_status Out/Doubtful, gsis_id
joined to pbp (verified 1:1). 'Questionable' treated as available.

Decisive readout: accuracy on the subset of games where a QB1 is out — does the
adjustment beat plain MARGIN there, and does it cost anything overall?

Run:  .venv/bin/python scripts/qb_injury_probe.py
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
MIN_DB = 150
HFA_GRID = (0.0, 1.0, 2.0, 3.0)              # points
PENALTY_GRID = (0.0, 3.0, 5.0, 7.0, 10.0)    # points subtracted when QB1 is out


# ---------------------------------------------------------------- data ------
def load_games_all():
    raw = urllib.request.urlopen(GAMES_URL, timeout=60, context=_SSL_CTX).read().decode()
    by: dict = {}
    for r in csv.DictReader(io.StringIO(raw)):
        if r["game_type"] != "REG" or not r.get("home_score"):
            continue
        s = int(r["season"])
        if s not in SEASONS:
            continue
        by.setdefault(s, []).append({
            "game_id": r["game_id"], "week": int(r["week"]),
            "home": r["home_team"], "away": r["away_team"],
            "hs": int(float(r["home_score"])), "as": int(float(r["away_score"])),
            "fav_home": (float(r["spread_line"]) > 0) if r.get("spread_line") else None})
    return by


def load_qb_pergame():
    import nflreadpy as nfl
    import polars as pl
    pbp = nfl.load_pbp(seasons=list(SEASONS)).filter(pl.col("season_type") == "REG")
    db = (pbp.filter((pl.col("qb_dropback") == 1) & pl.col("posteam").is_not_null())
             .group_by(["game_id", "posteam"]).agg(pl.len().alias("n")))
    passer = (pbp.filter(pl.col("passer_player_id").is_not_null()
                         & pl.col("posteam").is_not_null())
                 .group_by(["game_id", "posteam", "passer_player_id"]).agg(pl.len().alias("c"))
                 .sort("c", descending=True).group_by(["game_id", "posteam"]).first())
    out: dict = {}
    for r in db.iter_rows(named=True):
        out[(r["game_id"], r["posteam"])] = {"n": r["n"], "qb": None}
    for r in passer.iter_rows(named=True):
        e = out.get((r["game_id"], r["posteam"]))
        if e:
            e["qb"] = r["passer_player_id"]
    return out


def load_qb_out():
    import nflreadpy as nfl
    import polars as pl
    inj = nfl.load_injuries(seasons=list(SEASONS)).filter(
        (pl.col("position") == "QB")
        & (pl.col("report_status").is_in(["Out", "Doubtful"]))
        & pl.col("gsis_id").is_not_null())
    out: dict = {}
    for r in inj.iter_rows(named=True):
        out.setdefault((r["season"], r["week"], r["team"]), set()).add(r["gsis_id"])
    return out


def build_inj(G, qb_pg, qb_out):
    """inj[(game_id, team)] = True if the team's established QB1 is Out/Doubtful."""
    team_qb_db: dict = {}
    inj: dict = {}
    for season in SEASONS:
        for g in sorted(G[season], key=lambda x: x["week"]):
            for team in (g["home"], g["away"]):
                cand = [(qid, db) for (tm, qid), db in team_qb_db.items() if tm == team]
                qb1 = max(cand, key=lambda x: x[1])[0] if cand else None
                out_set = qb_out.get((season, g["week"], team), set())
                inj[(g["game_id"], team)] = qb1 is not None and qb1 in out_set
            for team in (g["home"], g["away"]):
                info = qb_pg.get((g["game_id"], team))
                if info and info["qb"]:
                    team_qb_db[(team, info["qb"])] = team_qb_db.get((team, info["qb"]), 0) + info["n"]
    return inj


# --------------------------------------------------------- snapshot + walk --
def snap_margin(games):
    net, n, snap = {}, {}, {}
    for wk in range(1, 19):
        snap[wk] = {t: net[t] / n[t] for t in n} if n else {}
        for g in (x for x in games if x["week"] == wk):
            for t, d in ((g["home"], g["hs"] - g["as"]), (g["away"], g["as"] - g["hs"])):
                net[t] = net.get(t, 0) + d; n[t] = n.get(t, 0) + 1
    return snap


def walk(games, snap, hfa, penalty, inj):
    """Rating in raw points; subtract `penalty` from a team whose QB1 is out.
    Returns [(game_id, pred_home_win, actual_home_win, injury_involved)]."""
    out = []
    for wk in range(MIN_WEEK, 19):
        rt = snap[wk]
        if not rt:
            continue
        for g in (x for x in games if x["week"] == wk):
            if g["home"] not in rt or g["away"] not in rt:
                continue
            ih = inj.get((g["game_id"], g["home"]), False)
            ia = inj.get((g["game_id"], g["away"]), False)
            rh = rt[g["home"]] - (penalty if ih else 0.0)
            ra = rt[g["away"]] - (penalty if ia else 0.0)
            out.append((g["game_id"], rh - ra + hfa > 0, g["hs"] > g["as"], ih or ia))
    return out


def acc(rows):
    return round(100 * sum(p == a for _, p, a, _ in rows) / len(rows), 1) if rows else 0.0


def acc_sub(rows):
    sub = [x for x in rows if x[3]]
    return (round(100 * sum(p == a for _, p, a, _ in sub) / len(sub), 1), len(sub)) if sub else (0.0, 0)


def fit(games, snap, inj, penalties):
    best = None
    for p in penalties:
        for h in HFA_GRID:
            a = acc(walk(games, snap, h, p, inj))
            if best is None or a > best[0]:
                best = (a, h, p)
    return best


# ----------------------------------------------------------------- main -----
if __name__ == "__main__":
    print("Loading games.csv ...")
    G = load_games_all()
    print("Loading pbp (starter id) + injury reports...")
    qb_pg = load_qb_pergame()
    qb_out = load_qb_out()
    inj = build_inj(G, qb_pg, qb_out)

    pairs = [(SEASONS[i], SEASONS[i + 1]) for i in range(len(SEASONS) - 1)]
    honest = {"MARGIN": [], "MARGIN+INJ": []}
    vegas = []
    pool_m, pool_i = [], []

    hdr = "fit->test    MARGIN   MARGIN+INJ    Vegas   (best penalty | QB-out games)"
    print("\n" + hdr + "\n" + "-" * len(hdr))
    for fit_y, test_y in pairs:
        sf, st = snap_margin(G[fit_y]), snap_margin(G[test_y])
        _, hm, _ = fit(G[fit_y], sf, inj, (0.0,))                 # plain margin
        _, hi, pi = fit(G[fit_y], sf, inj, PENALTY_GRID)          # margin + injury
        mrow = walk(G[test_y], st, hm, 0.0, inj)
        irow = walk(G[test_y], st, hi, pi, inj)
        veg = acc([(g["game_id"], g["fav_home"], g["hs"] > g["as"], False) for g in G[test_y]
                   if g["week"] >= MIN_WEEK and g["fav_home"] is not None])
        honest["MARGIN"].append(acc(mrow)); honest["MARGIN+INJ"].append(acc(irow))
        vegas.append(veg); pool_m += mrow; pool_i += irow
        _, ninj = acc_sub(irow)
        print(f"{fit_y}->{test_y}    {acc(mrow):5.1f}%     {acc(irow):5.1f}%     {veg:5.1f}%   "
              f"(pen={pi:.0f} pts | {ninj} games)")

    print("-" * len(hdr))
    am = round(statistics.mean(honest["MARGIN"]), 1)
    ai = round(statistics.mean(honest["MARGIN+INJ"]), 1)
    print(f"AVERAGE      {am:5.1f}%     {ai:5.1f}%     {round(statistics.mean(vegas),1):5.1f}%")

    print("\n=== DECISIVE SUBSET: games where a QB1 was OUT (pooled 4 test seasons) ===")
    ms, n = acc_sub(pool_m)
    is_, _ = acc_sub(pool_i)
    print(f"  {n} QB-out games:   plain MARGIN {ms:.1f}%   ->   MARGIN+INJ {is_:.1f}%   "
          f"(delta {is_ - ms:+.1f})")
    print("  Overall cost/benefit is the AVERAGE row above; this is where the signal lives.")
    print("\nHonest rule: only blind TEST numbers may be shown as accuracy.")
