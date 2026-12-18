"""Backtest the shadow projection model against every graded play already in ev_plays_log.csv.

For each graded NBA / NHL / NFL play it rebuilds what the model would have said at the time:
only games that started before that play's game are used, so no future results leak in. It then
compares four versions of the model on exactly the same plays:

  V1       the original model (no hurdle, spread from past totals)
  Hurdle   NFL rush/receiving yards get a chance-of-zero hurdle
  Split    NBA/NHL spread built from minutes variance + per-minute rate variance
  V2 both  Hurdle + Split

and reports:
  A. projection accuracy  (MAE / RMSE vs the actual stat, next to the book's line as a baseline)
  B. probability accuracy (Brier, log loss, calibration, next to the bet price and the scanner's fair price)
  C. betting              (flat 1u record / ROI when the model agrees vs disagrees, overall, Lucky,
                           Retail, by sport and market, and both halves of the period)

Nothing here changes the play log. Output: backtest_report.txt and backtest_model.csv
(one row per play with every version's numbers), plus the report posted to Discord.

Limits (data we don't have): rosters are today's, so players traded since a play can't be found;
ESPN game logs have no injuries, lineups, snaps or routes; odds and results are the ones already
in the log (no new odds history is pulled).
"""
import csv
import math
import os
import sys
from collections import defaultdict
from datetime import timedelta

import requests

import model
import scanner
from common import load_rows, meets_lucky, meets_retail, parse_american, parse_iso, safe_float

OUT_CSV = "backtest_model.csv"
OUT_TXT = "backtest_report.txt"
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
VARIANTS = [
    ("V1", dict(hurdle=False, split_var=False)),
    ("Hurdle", dict(hurdle=True, split_var=False)),
    ("Split", dict(hurdle=False, split_var=True)),
    ("V2 both", dict(hurdle=True, split_var=True)),
]
LIVE = "V1" if not (model.USE_HURDLE or model.USE_SPLIT_VAR) else \
    {(True, False): "Hurdle", (False, True): "Split", (True, True): "V2 both"}[(model.USE_HURDLE, model.USE_SPLIT_VAR)]
CUTOFF_HOURS = 3          # only games that started at least this long before the play's game
STRONG_EDGE = 5.0         # "model strongly agrees" threshold, percent


def dec_odds(odds):
    o = parse_american(odds)
    return 1 + o / 100 if o > 0 else 1 + 100 / abs(o)


def flat_profit(r):
    """Flat 1-unit result at the logged odds: pushes and voids return the stake."""
    if r["Result"] == "WIN":
        return dec_odds(r["Odds"]) - 1
    if r["Result"] == "LOSS":
        return -1.0
    return 0.0


# ------------------------------------------------------------------ build predictions
def build():
    rows = load_rows()
    eligible = [r for r in rows
                if r["Result"] in ("WIN", "LOSS", "PUSH")
                and model.supports(r["Sport"], r["Market"])
                and safe_float(r["Line"]) is not None and r.get("Odds")]
    print(f"{len(eligible)} graded NBA/NHL/NFL plays in supported markets")
    out, status = [], defaultdict(int)
    for i, r in enumerate(eligible, 1):
        if i % 250 == 0:
            print(f"  {i}/{len(eligible)}")
        start = parse_iso(r.get("Commence Time"))
        if start is None:
            status["no start time"] += 1
            continue
        try:
            games = scanner.model_games(r, before=start - timedelta(hours=CUTOFF_HOURS))
        except Exception as e:                       # one bad lookup never stops the backtest
            print(f"  lookup error {type(e).__name__}: {e}")
            games = None
        if games is None:
            status["game or player not found on ESPN"] += 1
            continue
        line = safe_float(r["Line"])
        under = r["Side"].strip().lower() == "under"
        dec = dec_odds(r["Odds"])
        rec = {"row": r, "under": under, "dec": dec, "price": 1 / dec, "profit": flat_profit(r),
               "actual": safe_float(r.get("Actual")), "line": line,
               "mkt": (safe_float(r.get("True Prob %")) or 0) / 100 or None,
               "date": (r["Timestamp"] or "")[:10], "games": len(games)}
        ok = False
        for name, kw in VARIANTS:
            res = model.project(games, r["Sport"], r["Market"], line, **kw)
            if not res:
                continue
            ok = True
            p = res["p_under"] if under else res["p_over"]
            p_raw = res["p_under_raw"] if under else res["p_over_raw"]
            rec[name] = {"p": p, "proj": res["proj"],
                         "edge": model.expected_value(p_raw, res["p_push"], dec) * 100}
        if not ok:
            status["too few earlier games"] += 1
            continue
        status["modeled"] += 1
        out.append(rec)
    return eligible, out, status


# ------------------------------------------------------------------ report helpers
def table(header, rows, widths):
    fmt = lambda cells: "".join(str(c).rjust(w) if i else str(c).ljust(w) for i, (c, w) in enumerate(zip(cells, widths)))
    return "\n".join([fmt(header)] + [fmt(r) for r in rows])


def record(recs):
    w = sum(x["row"]["Result"] == "WIN" for x in recs)
    l = sum(x["row"]["Result"] == "LOSS" for x in recs)
    p = sum(x["row"]["Result"] == "PUSH" for x in recs)
    return f"{w}-{l}" + (f"-{p}" if p else "")


def roi(recs):
    if not recs:
        return "—"
    prof = [x["profit"] for x in recs]
    m = sum(prof) / len(prof)
    sd = math.sqrt(sum((v - m) ** 2 for v in prof) / max(len(prof) - 1, 1))
    return f"{m * 100:+.1f}% ±{1.96 * sd / math.sqrt(len(prof)) * 100:.0f}"


def brier_ll(pairs):
    """pairs: (prob, won). Returns (brier, log loss)."""
    if not pairs:
        return None, None
    b = sum((p - y) ** 2 for p, y in pairs) / len(pairs)
    ll = -sum(math.log(min(max(p if y else 1 - p, 1e-6), 1)) for p, y in pairs) / len(pairs)
    return b, ll


def split_line(label, recs, v):
    m = [x for x in recs if v in x]
    agree = [x for x in m if x[v]["edge"] > 0]
    strong = [x for x in m if x[v]["edge"] >= STRONG_EDGE]
    dis = [x for x in m if x[v]["edge"] <= 0]
    return [label, str(len(m)), record(agree), roi(agree), record(strong), roi(strong), record(dis), roi(dis)]


SPLIT_HDR = ["", "Plays", "Agree", "ROI", f"Edge≥{STRONG_EDGE:.0f}", "ROI", "Disagree", "ROI"]
SPLIT_W = [24, 6, 11, 13, 11, 13, 11, 13]


def report(eligible, recs, status):
    S = []
    S.append(f"MODEL BACKTEST • live version = {LIVE} • {len(recs)} plays modeled of {len(eligible)} eligible")
    if recs:
        S.append(f"Plays logged {min(x['date'] for x in recs)} to {max(x['date'] for x in recs)}; "
                 f"each prediction uses only games played before that game (≥{CUTOFF_HOURS}h earlier).")
    S.append("Coverage: " + " • ".join(f"{k} {v}" for k, v in sorted(status.items(), key=lambda kv: -kv[1])))
    cov = defaultdict(lambda: [0, 0])
    for r in eligible:
        cov[r["Sport"]][0] += 1
    for x in recs:
        cov[x["row"]["Sport"]][1] += 1
    S.append("By sport: " + " • ".join(f"{k.split('_')[1].upper()} {v[1]}/{v[0]}" for k, v in sorted(cov.items())))

    # A. projection accuracy
    S.append("\nA. PROJECTION ACCURACY (projected stat vs actual; 'Line' = the book's line as the projection)")
    rows = []
    groups = [("All", lambda x: True)] + [(k.split("_")[1].upper(), (lambda k: lambda x: x["row"]["Sport"] == k)(k))
                                           for k in sorted(model.MODEL_SPORTS)]
    for label, f in groups:
        sub = [x for x in recs if f(x) and x["actual"] is not None]
        if not sub:
            continue
        cells = [label, str(len(sub)),
                 f"{sum(abs(x['line'] - x['actual']) for x in sub) / len(sub):.2f}"]
        for v, _ in VARIANTS:
            s2 = [x for x in sub if v in x]
            cells.append(f"{sum(abs(x[v]['proj'] - x['actual']) for x in s2) / len(s2):.2f}" if s2 else "—")
        bias = [x[LIVE]["proj"] - x["actual"] for x in sub if LIVE in x]
        cells.append(f"{sum(bias) / len(bias):+.2f}" if bias else "—")
        rows.append(cells)
    S.append(table(["MAE", "Plays", "Line"] + [v for v, _ in VARIANTS] + [f"Bias {LIVE}"], rows, [6, 6, 7, 8, 8, 8, 9, 13]))
    rmse = []
    for label, f in groups:
        sub = [x for x in recs if f(x) and x["actual"] is not None and LIVE in x]
        if sub:
            rmse.append(f"{label} {math.sqrt(sum((x[LIVE]['proj'] - x['actual']) ** 2 for x in sub) / len(sub)):.2f} "
                        f"(line {math.sqrt(sum((x['line'] - x['actual']) ** 2 for x in sub) / len(sub)):.2f})")
    S.append(f"RMSE {LIVE}: " + " • ".join(rmse))
    mk = defaultdict(list)
    for x in recs:
        if x["actual"] is not None and LIVE in x:
            mk[(x["row"]["Sport"].split("_")[1].upper(), x["row"]["Market"])].append(x)
    rows = [[f"{s} {m}"[:24], str(len(v)), f"{sum(abs(x['line'] - x['actual']) for x in v) / len(v):.2f}",
             f"{sum(abs(x[LIVE]['proj'] - x['actual']) for x in v) / len(v):.2f}"]
            for (s, m), v in sorted(mk.items(), key=lambda kv: -len(kv[1])) if len(v) >= 30]
    if rows:
        S.append("By market (30+ plays):\n" + table(["", "Plays", "Line", LIVE], rows, [26, 6, 7, 7]))

    # B. probability accuracy
    S.append("\nB. PROBABILITY ACCURACY (wins/losses only; lower is better)\n"
             "'Bet price' = 1/decimal odds where the play was logged (vig included): the benchmark a model must beat.\n"
             "'Scanner fair' = the scanner's True Prob % (it runs a few points high, so it is not a fair benchmark).")
    wl = [x for x in recs if x["row"]["Result"] in ("WIN", "LOSS") and x["mkt"]]
    rows = []
    for v in ["Bet price", "Scanner fair"] + [v for v, _ in VARIANTS] + [f"Blend {LIVE}+Price"]:
        pairs = []
        for x in wl:
            y = x["row"]["Result"] == "WIN"
            if v == "Bet price":
                pairs.append((x["price"], y))
            elif v == "Scanner fair":
                pairs.append((x["mkt"], y))
            elif v.startswith("Blend"):
                if LIVE in x:
                    pairs.append(((x[LIVE]["p"] + x["price"]) / 2, y))
            elif v in x:
                pairs.append((x[v]["p"], y))
        b, ll = brier_ll(pairs)
        if b is not None:
            avg = sum(p for p, _ in pairs) / len(pairs) * 100
            act = sum(y for _, y in pairs) / len(pairs) * 100
            rows.append([v, str(len(pairs)), f"{b:.4f}", f"{ll:.4f}", f"{avg:.1f}", f"{act:.1f}"])
    S.append(table(["", "Plays", "Brier", "LogLoss", "Pred%", "Won%"], rows, [20, 6, 8, 8, 7, 7]))
    bins = [(0, 45), (45, 50), (50, 55), (55, 60), (60, 65), (65, 70), (70, 75), (75, 101)]
    rows = []
    for lo, hi in bins:
        sub = [x for x in wl if LIVE in x and lo <= x[LIVE]["p"] * 100 < hi]
        if not sub:
            continue
        pred = sum(x[LIVE]["p"] for x in sub) / len(sub) * 100
        mkt = sum(x["price"] for x in sub) / len(sub) * 100
        act = sum(x["row"]["Result"] == "WIN" for x in sub) / len(sub) * 100
        lab = f"<{hi}%" if lo == 0 else (f"{lo}%+" if hi > 100 else f"{lo}-{hi - 0.1:g}%")
        rows.append([lab, str(len(sub)), f"{pred:.1f}", f"{mkt:.1f}", f"{act:.1f}", f"{act - pred:+.1f}"])
    S.append(f"Calibration, {LIVE} (bucket = model's win chance for the side logged):\n"
             + table(["Model", "Plays", "Model%", "Price%", "Won%", "Won−Model"], rows, [10, 6, 7, 7, 6, 10]))

    # C. betting
    S.append(f"\nC. BETTING (flat 1u at the logged odds; ± = 95% range; agree = model edge > 0)")
    S.append("By version, all plays:\n" + table(SPLIT_HDR, [split_line(v, recs, v) for v, _ in VARIANTS], SPLIT_W))
    rule_rows = [split_line(lab, [x for x in recs if f(x["row"])], LIVE)
                 for lab, f in [("All plays", lambda r: True), ("Lucky", meets_lucky), ("Retail", meets_retail)]]
    S.append(f"Rules ({LIVE}):\n" + table(SPLIT_HDR, rule_rows, SPLIT_W))
    sp = [split_line(k.split("_")[1].upper(), [x for x in recs if x["row"]["Sport"] == k], LIVE)
          for k in sorted(model.MODEL_SPORTS)]
    S.append(f"By sport ({LIVE}):\n" + table(SPLIT_HDR, sp, SPLIT_W))
    mk = defaultdict(list)
    for x in recs:
        mk[(x["row"]["Sport"].split("_")[1].upper(), x["row"]["Market"], x["row"]["Side"])].append(x)
    rows = [split_line(f"{s} {m} {sd[0]}"[:24], v, LIVE) for (s, m, sd), v in sorted(mk.items(), key=lambda kv: -len(kv[1]))
            if len(v) >= 40]
    if rows:
        S.append(f"By market + side, 40+ plays ({LIVE}):\n" + table(SPLIT_HDR, rows, SPLIT_W))
    dates = sorted({x["date"] for x in recs})
    if len(dates) >= 4:
        mid = dates[len(dates) // 2]
        halves = [(f"{dates[0][5:]} to {dates[len(dates) // 2 - 1][5:]}", [x for x in recs if x["date"] < mid]),
                  (f"{mid[5:]} to {dates[-1][5:]}", [x for x in recs if x["date"] >= mid])]
        S.append(f"Does it hold up? First half vs second half ({LIVE}):\n"
                 + table(SPLIT_HDR, [split_line(lab, v, LIVE) for lab, v in halves], SPLIT_W))
    S.append("\nNotes: odds and results are the ones in your log (real prices you were shown). "
             "The model's settings were fixed before this test, not tuned on these plays. "
             "Rosters are current, so players traded since their play are skipped. "
             "No injury, lineup, snap or route data exists in ESPN game logs, so the model can't see them.")
    return "\n".join(S)


def write_csv(recs):
    cols = ["Timestamp", "Sport", "Game", "Player", "Market", "Side", "Line", "Odds", "Bookmaker", "Result",
            "Actual", "True Prob %", "Lucky", "Retail", "Games Used"]
    for v, _ in VARIANTS:
        cols += [f"{v} Proj", f"{v} Prob %", f"{v} Edge %"]
    with open(OUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for x in recs:
            r = x["row"]
            line = [r["Timestamp"], r["Sport"], r["Game"], r["Player"], r["Market"], r["Side"], r["Line"], r["Odds"],
                    r["Bookmaker"], r["Result"], r.get("Actual", ""), r.get("True Prob %", ""),
                    "Y" if meets_lucky(r) else "", "Y" if meets_retail(r) else "", x["games"]]
            for v, _ in VARIANTS:
                d = x.get(v)
                line += [f"{d['proj']:.2f}", f"{d['p'] * 100:.1f}", f"{d['edge']:.2f}"] if d else ["", "", ""]
            w.writerow(line)


def post_discord(text):
    if not DISCORD_WEBHOOK_URL:
        return
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        if len(cur) + len(block) + 2 > 1800:
            chunks.append(cur)
            cur = ""
        cur += block + "\n\n"
    if cur.strip():
        chunks.append(cur)
    for i, c in enumerate(chunks, 1):
        body = c.strip()
        if len(body) > 1900:
            body = body[:1900] + "\n…(full report in backtest_report.txt)"
        try:
            requests.post(DISCORD_WEBHOOK_URL, timeout=10,
                          json={"content": f"🧮 **Model backtest {i}/{len(chunks)}**\n```\n{body}\n```"})
        except requests.RequestException:
            pass


def main():
    eligible, recs, status = build()
    text = report(eligible, recs, status)
    print("\n" + text)
    with open(OUT_TXT, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    write_csv(recs)
    post_discord(text)


if __name__ == "__main__":
    sys.exit(main())
