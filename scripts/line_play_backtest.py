"""
LINE-PLAY vs THE SPREAD — does offensive-line / defensive-line play beat the
closing number? (Chris's thesis: trenches + run game win football.)

Same honest discipline as the other harnesses: fit year N -> blind-test N+1,
prior-weeks-only rolling stats, MIN_WEEK=5. We build trench power ratings from
play-by-play, fit a ratings->points map on the fit season (OLS), predict the
test season, and BET vs the closing spread. Break-even at -110 juice = 52.4%.

Line-play components (per team, season-to-date, z-scored across the league):
  OL pass-pro  : sack rate + QB-hit rate ALLOWED on dropbacks   (lower = better)
  OL run-block : rush yards/att + stuff rate (runs <=0 yds)      (guarded)
  DL pass-rush : sack rate + QB-hit rate GENERATED               (higher = better)
  DL run-stop  : rush yards/att allowed + stuffs forced
Ratings tested:
  OL     = pass-pro + run-block
  DL     = pass-rush + run-stop
  BOTH   = OL + DL                (overall trench power)
  PASS   = pass-pro + pass-rush   (pressure battle only)
  RUN    = run-block + run-stop   (run-game trenches only)
Reference: MARGIN (net points) ATS, and the Vegas favorite SU rate.

Reality check: the closing spread already prices line play. For trenches to beat
it, the market must MIS-price them. Expect ~50% (no edge) unless the data says
otherwise. Run:  .venv/bin/python scripts/line_play_backtest.py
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
BREAKEVEN = 52.4
MODELS = ["OL", "DL", "BOTH", "PASS", "RUN"]


# ---------------------------------------------------------------- data ------
def load_games():
    raw = urllib.request.urlopen(GAMES_URL, timeout=60, context=_SSL_CTX).read().decode()
    by: dict = {}
    for r in csv.DictReader(io.StringIO(raw)):
        if r["game_type"] != "REG" or not r.get("home_score") or not r.get("spread_line"):
            continue
        s = int(r["season"])
        if s not in SEASONS:
            continue
        by.setdefault((s, int(r["week"]), r["home_team"]), {
            "away": r["away_team"], "margin": int(float(r["home_score"])) - int(float(r["away_score"])),
            "spread": float(r["spread_line"])})
    return by


def load_line_stats():
    """(season, team, week) -> weekly line-play counts (offense + defense)."""
    import nflreadpy as nfl
    import polars as pl
    pbp = nfl.load_pbp(seasons=list(SEASONS)).filter(pl.col("season_type") == "REG")
    db = pbp.filter((pl.col("qb_dropback") == 1) & pl.col("posteam").is_not_null()
                    & pl.col("defteam").is_not_null())
    runs = pbp.filter((pl.col("play_type") == "run") & pl.col("posteam").is_not_null()
                      & pl.col("defteam").is_not_null()).with_columns(
        (pl.col("yards_gained") <= 0).cast(pl.Int32).alias("stuffed"))

    offp = db.group_by(["season", "posteam", "week"]).agg(
        pl.len().alias("dbk"), pl.col("sack").sum().alias("sk_a"), pl.col("qb_hit").sum().alias("qh_a"))
    defp = db.group_by(["season", "defteam", "week"]).agg(
        pl.len().alias("odbk"), pl.col("sack").sum().alias("sk_m"), pl.col("qb_hit").sum().alias("qh_m"))
    offr = runs.group_by(["season", "posteam", "week"]).agg(
        pl.len().alias("ra"), pl.col("yards_gained").sum().alias("ry"), pl.col("stuffed").sum().alias("st_o"))
    defr = runs.group_by(["season", "defteam", "week"]).agg(
        pl.len().alias("raa"), pl.col("yards_gained").sum().alias("rya"), pl.col("stuffed").sum().alias("st_m"))

    out: dict = {}
    def cell(season, team, week):
        return out.setdefault((season, team, week), {"dbk": 0, "sk_a": 0, "qh_a": 0,
            "odbk": 0, "sk_m": 0, "qh_m": 0, "ra": 0, "ry": 0, "st_o": 0,
            "raa": 0, "rya": 0, "st_m": 0})
    for r in offp.iter_rows(named=True):
        c = cell(r["season"], r["posteam"], r["week"]); c.update(dbk=r["dbk"], sk_a=r["sk_a"], qh_a=r["qh_a"])
    for r in defp.iter_rows(named=True):
        c = cell(r["season"], r["defteam"], r["week"]); c.update(odbk=r["odbk"], sk_m=r["sk_m"], qh_m=r["qh_m"])
    for r in offr.iter_rows(named=True):
        c = cell(r["season"], r["posteam"], r["week"]); c.update(ra=r["ra"], ry=r["ry"], st_o=r["st_o"])
    for r in defr.iter_rows(named=True):
        c = cell(r["season"], r["defteam"], r["week"]); c.update(raa=r["raa"], rya=r["rya"], st_m=r["st_m"])
    return out


# --------------------------------------------------------- rating building --
def zdict(d):
    vals = list(d.values())
    m, sd = statistics.mean(vals), statistics.pstdev(vals) or 1.0
    return {k: (v - m) / sd for k, v in d.items()}


def season_samples(season, games, stats):
    """For one season, return {model: [(rating_diff, margin, spread)]} using
    prior-weeks-only rolling line stats (net-points MARGIN included too)."""
    cum: dict = {}
    net, gp = {}, {}                         # for MARGIN reference
    samples = {m: [] for m in MODELS + ["MARGIN"]}
    for wk in range(1, 19):
        # ---- rate the teams that have enough prior data ----
        rated = [t for t, c in cum.items()
                 if c["dbk"] and c["odbk"] and c["ra"] and c["raa"]]
        if wk >= MIN_WEEK and len(rated) >= 8:
            sr_a = zdict({t: -cum[t]["sk_a"] / cum[t]["dbk"] for t in rated})
            qh_a = zdict({t: -cum[t]["qh_a"] / cum[t]["dbk"] for t in rated})
            ypc_o = zdict({t: cum[t]["ry"] / cum[t]["ra"] for t in rated})
            st_o = zdict({t: -cum[t]["st_o"] / cum[t]["ra"] for t in rated})
            sr_m = zdict({t: cum[t]["sk_m"] / cum[t]["odbk"] for t in rated})
            qh_m = zdict({t: cum[t]["qh_m"] / cum[t]["odbk"] for t in rated})
            ypc_a = zdict({t: -cum[t]["rya"] / cum[t]["raa"] for t in rated})
            st_m = zdict({t: cum[t]["st_m"] / cum[t]["raa"] for t in rated})
            R = {}
            for t in rated:
                olp, olr = sr_a[t] + qh_a[t], ypc_o[t] + st_o[t]
                dlp, dlr = sr_m[t] + qh_m[t], ypc_a[t] + st_m[t]
                R[t] = {"OL": olp + olr, "DL": dlp + dlr, "BOTH": olp + olr + dlp + dlr,
                        "PASS": olp + dlp, "RUN": olr + dlr,
                        "MARGIN": (net[t] / gp[t]) if gp.get(t) else 0.0}
            for (s, w, home), g in games.items():
                if s != season or w != wk:
                    continue
                away = g["away"]
                if home in R and away in R:
                    for m in MODELS + ["MARGIN"]:
                        samples[m].append((R[home][m] - R[away][m], g["margin"], g["spread"]))
        # ---- accumulate THIS week (after rating) ----
        for (s, w, home), g in games.items():
            if s != season or w != wk:
                continue
            for t, diff in ((home, g["margin"]), (g["away"], -g["margin"])):
                net[t] = net.get(t, 0) + diff; gp[t] = gp.get(t, 0) + 1
        for t in list({k[1] for k in stats if k[0] == season and k[2] == wk}):
            c = cum.setdefault(t, {k: 0 for k in stats[(season, t, wk)]})
            for k, v in stats[(season, t, wk)].items():
                c[k] += v
    return samples


# --------------------------------------------------------------- scoring ----
def ols(xy):
    xs = [x for x, _, _ in xy]; ys = [y for _, y, _ in xy]
    mx, my = statistics.mean(xs), statistics.mean(ys)
    var = sum((x - mx) ** 2 for x in xs) or 1.0
    a = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var
    return a, my - a * mx


def grade_ats(fit_xy, test_xy):
    a, b = ols(fit_xy)
    w = l = p = su_c = su_n = 0
    for rdiff, margin, spread in test_xy:
        pred = a * rdiff + b
        # SU
        su_n += 1; su_c += (pred > 0) == (margin > 0)
        # ATS
        cover = margin - spread
        if cover == 0:
            p += 1; continue
        if (pred > spread) == (cover > 0):
            w += 1
        else:
            l += 1
    ats = round(100 * w / (w + l), 1) if (w + l) else 0.0
    roi = round(100 * (0.909 * w - l) / (w + l), 1) if (w + l) else 0.0
    su = round(100 * su_c / su_n, 1) if su_n else 0.0
    return w, l, p, ats, roi, su


# ----------------------------------------------------------------- main -----
if __name__ == "__main__":
    print("Loading games.csv + play-by-play line stats...")
    G = load_games()
    S = load_line_stats()
    print("Building rolling trench ratings per season...")
    SAMP = {s: season_samples(s, G, S) for s in SEASONS}
    pairs = [(SEASONS[i], SEASONS[i + 1]) for i in range(len(SEASONS) - 1)]

    # Vegas SU baseline per test season
    def vegas_su(season):
        n = c = 0
        for (s, w, home), g in G.items():
            if s == season and w >= MIN_WEEK:
                fav_home = g["spread"] > 0
                n += 1; c += fav_home == (g["margin"] > 0)
        return round(100 * c / n, 1) if n else 0.0

    print("\n== AGAINST THE SPREAD (blind test seasons) — ATS% / ROI@-110 ==")
    hdr = "model    " + "  ".join(f"{y}" for _, y in pairs) + "    POOLED    SU%"
    print(hdr + "\n" + "-" * len(hdr))
    for m in MODELS + ["MARGIN"]:
        pool_fit_test = []
        cells, su_all = [], []
        for fit_y, test_y in pairs:
            _, _, _, ats, roi, su = grade_ats(SAMP[fit_y][m], SAMP[test_y][m])
            cells.append(f"{ats:.1f}")
            pool_fit_test.append((SAMP[fit_y][m], SAMP[test_y][m]))
            su_all.append(su)
        # pooled: concat all fit sets and all test sets
        allfit = [x for fs, _ in pool_fit_test for x in fs]
        alltest = [x for _, ts in pool_fit_test for x in ts]
        _, _, _, pats, proi, psu = grade_ats(allfit, alltest)
        star = " *" if pats > BREAKEVEN else ""
        print(f"{m:6}   " + "  ".join(f"{x:>5}%" for x in cells) +
              f"    {pats:5.1f}% ({proi:+.1f}%){star}   {round(statistics.mean(su_all),1)}%")

    vs = [vegas_su(y) for _, y in pairs]
    print("-" * len(hdr))
    print(f"Vegas favorite SU (context): " + "  ".join(f"{v:.1f}%" for v in vs) +
          f"   avg {round(statistics.mean(vs),1)}%")
    print(f"\nATS break-even at -110 = {BREAKEVEN}%.  * = pooled ATS above break-even.")
    print("Reminder: closing line prices line play; ~50% here means no spread edge.")
