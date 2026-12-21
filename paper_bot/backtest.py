"""
Backtester: replays the second-by-second prices the bot recorded
(data/prices/*.csv.gz) through many rule combinations at once.

Every combination trades the same recorded markets with a flat $100 per
trade (fees included), so the results compare fairly.

  python backtest.py                    all three tables + best times of day
  python backtest.py --top 40           show more rows
  python backtest.py --series KXBTC15M  one coin only
  python backtest.py --trades "<rule name from a table>"   list that rule's trades

Favorite rules (the original strategy):
  stop   sell if the bid drops below this (none = hold to the end)
  win    only buy with this many seconds or less left (and more than 30)
  cap    don't pay more than this
  entry  buy when a side's price reaches this
  hold   price must stay qualified this many seconds first (filters spikes)
  calm   skip if the price swung more than this many cents in the last 60s
  model  only buy if the coin-price model gives the side at least this chance
Underdog rules: buy the cheap side (<= max) when the market swung >= swing in
  the last 60s; tp = sell when the price hits 2x/3x/... what it paid, or a fixed
  price like 50c (none = hold to the end).
Predict rules: buy whichever side the coin-price model says is underpriced:
  model odds >= prob and at least `edge` cents above the price (50-95c).
"""
import argparse
import csv
import glob
import gzip
import math
import os
from collections import defaultdict
from datetime import datetime
from itertools import product
from zoneinfo import ZoneInfo

import bot

HERE = os.path.dirname(os.path.abspath(__file__))
ET = ZoneInfo("America/New_York")


def num(x):
    return float(x) if x not in (None, "", "None") else None


def load(prices_dir, series=None):
    """{ticker: (rows, result, info)}; rows = [(seconds_left, quote, model_p)] most time left first."""
    results = {}
    rpath = os.path.join(prices_dir, "results.csv")
    if os.path.exists(rpath):
        with open(rpath) as f:
            for r in csv.DictReader(f):
                results[r["ticker"]] = r
    ticks = defaultdict(list)
    for path in sorted(glob.glob(os.path.join(prices_dir, "prices_*.csv.gz"))):
        try:
            with gzip.open(path, "rt", newline="") as f:
                for r in csv.DictReader(f):
                    if float(r["seconds_left"]) > 300 or (series and r["series"] not in series):
                        continue
                    ticks[r["ticker"]].append((
                        float(r["seconds_left"]),
                        {k: num(r[k]) for k in ("yes_bid", "yes_ask", "no_bid", "no_ask")},
                        num(r.get("model_p"))))
        except (EOFError, OSError):
            pass  # a run that was cancelled mid-write: keep what was read
    markets = {}
    for t, rows in ticks.items():
        if t in results:
            rows.sort(key=lambda x: -x[0])
            markets[t] = (rows, results[t]["result"],
                          {"series": results[t]["series"], "close_time": results[t]["close_time"]})
    return markets


def swing(rows, i, lookback=60):
    """How far the Yes price moved (high minus low) in the `lookback` seconds before rows[i]."""
    now = rows[i][0]
    vals = []
    for r in rows[max(0, i - lookback * 2):i + 1]:
        if r[0] - now <= lookback:
            q = r[1]
            yb, ya = q.get("yes_bid"), q.get("yes_ask")
            mid = (yb + ya) / 2 if yb is not None and ya is not None else (ya if ya is not None else yb)
            if mid is not None:
                vals.append(mid)
    return max(vals) - min(vals) if vals else 0


# ----------------------------------------------------------------------------
# Entry pickers: given rows[i], return a side or None
# ----------------------------------------------------------------------------

def favorite_picker(rule):
    cfg = {"entry_threshold_cents": rule["entry"], "max_entry_price_cents": rule["cap"]}
    hold, calm, need = rule.get("hold", 0), rule.get("calm"), rule.get("model")
    state = {"since": None, "side": None}

    def pick(rows, i):
        secs, q = rows[i][0], rows[i][1]
        s, _ = bot.pick_entry(q, cfg)
        if s != state["side"]:
            state["since"], state["side"] = (secs, s) if s else (None, None)
        if not s or state["since"] - secs < hold:
            return None
        if calm is not None and swing(rows, i) > calm:
            return None
        if need is not None:
            p = rows[i][2] if len(rows[i]) > 2 else None
            if p is None or (p if s == "yes" else 1 - p) < need:
                return None
        return s
    return pick


def underdog_picker(rule):
    def pick(rows, i):
        q = rows[i][1]
        if swing(rows, i) < rule["swing"]:
            return None
        cheap = [(q[f"{s}_ask"], s) for s in ("yes", "no")
                 if q.get(f"{s}_ask") is not None and 3 <= q[f"{s}_ask"] <= rule["max"]]
        return min(cheap)[1] if cheap else None
    return pick


def predict_picker(rule):
    def pick(rows, i):
        q, p = rows[i][1], (rows[i][2] if len(rows[i]) > 2 else None)
        if p is None:
            return None
        best = None
        for s in ("yes", "no"):
            ask, sp = q.get(f"{s}_ask"), (p if s == "yes" else 1 - p)
            if ask is None or not (50 <= ask <= 95):
                continue
            edge = sp * 100 - ask
            if sp >= rule["prob"] and edge >= rule["edge"] and (not best or edge > best[0]):
                best = (edge, s)
        return best[1] if best else None
    return pick


# ----------------------------------------------------------------------------
# Simulation
# ----------------------------------------------------------------------------

def simulate(rows, result, rule, pick=None, fee_rate=0.07, stake=100.0, cutoff=30):
    """Returns a trade dict or None if the rule never entered this market."""
    pick = pick or favorite_picker(rule)
    entry_i = side = None
    for i, r in enumerate(rows):
        if cutoff < r[0] <= rule["window"]:
            s = pick(rows, i)
            if s:
                entry_i, side = i, s
                break
    if entry_i is None:
        return None
    ask = rows[entry_i][1][f"{side}_ask"]
    n = math.floor(stake / (ask / 100))
    if n < 1:
        return None
    cost = n * ask / 100 + bot.taker_fee(n, ask, fee_rate)
    exit_how, exit_px, exit_fee = None, None, 0.0
    stop, tp = rule.get("stop"), rule.get("tp")
    for r in rows[entry_i + 1:]:
        bid = r[1].get(f"{side}_bid")
        if bid is None:
            continue
        if tp and bid >= min(99, tp_price(tp, ask)):
            exit_how, exit_px = "take_profit", bid
        elif stop is not None and bid < stop:
            exit_how, exit_px = "stop_loss", bid
        if exit_how:
            exit_fee = bot.taker_fee(n, exit_px, fee_rate)
            break
    if exit_how is None:
        won = result == side
        exit_how, exit_px = ("settled_win" if won else "settled_loss"), (100 if won else 0)
    pnl = n * exit_px / 100 - exit_fee - cost
    return {"side": side, "secs_left": rows[entry_i][0], "entry": ask, "exit": exit_px,
            "how": exit_how, "pnl": round(pnl, 2)}


def tp_price(tp, ask):
    """tp like 3 (= 3x the entry price) or "50c" (= a fixed 50c)."""
    if isinstance(tp, str) and tp.endswith("c"):
        return float(tp[:-1])
    return ask * tp


def fav_name(r):
    stop = "nostop" if r["stop"] is None else f"stop{r['stop']:g}"
    name = f"{stop} win{r['window']} cap{r['cap']:g} entry{r['entry']:g}"
    if r.get("hold"):
        name += f" hold{r['hold']:g}"
    if r.get("calm") is not None:
        name += f" calm{r['calm']:g}"
    if r.get("model") is not None:
        name += f" model{r['model']:g}"
    return name


def dog_name(r):
    tp = r["tp"]
    tp = "none" if tp is None else (tp if isinstance(tp, str) else f"{tp:g}x")
    return f"underdog max{r['max']:g} swing{r['swing']:g} tp{tp}"


def pred_name(r):
    return f"predict prob{r['prob']:g} edge{r['edge']:g}"


def parse_list(s, allow_none=False):
    out = []
    for x in s.split(","):
        x = x.strip().lower()
        out.append(None if allow_none and x in ("none", "no") else float(x))
    return out


def parse_tps(s):
    out = []
    for x in s.split(","):
        x = x.strip().lower()
        out.append(None if x in ("none", "no") else (x if x.endswith("c") else float(x)))
    return out


def run_rules(markets, rules, name_fn, picker_fn):
    out = []
    for r in rules:
        trades = []
        for t, (rows, res, info) in markets.items():
            tr = simulate(rows, res, r, picker_fn(r))
            if tr:
                tr.update(ticker=t, **info)
                trades.append(tr)
        out.append((name_fn(r), trades))
    return out


def summarize(name, trades):
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    return {"name": name, "trades": len(trades),
            "win": 100 * len(wins) / len(trades) if trades else 0,
            "exits": sum(t["how"] in ("stop_loss", "take_profit") for t in trades),
            "pnl": sum(t["pnl"] for t in trades),
            "avg_win": sum(t["pnl"] for t in wins) / len(wins) if wins else 0,
            "avg_loss": sum(t["pnl"] for t in losses) / len(losses) if losses else 0}


def print_table(title, results, top):
    rows = sorted((summarize(n, t) for n, t in results), key=lambda x: -x["pnl"])
    print(f"\n=== {title} ===")
    print(f"{'rules':<52}{'trades':>7}{'win %':>7}{'sold':>6}{'P&L':>10}{'avg win':>9}{'avg loss':>10}")
    for x in rows[:top]:
        print(f"{x['name']:<52}{x['trades']:>7}{x['win']:>6.0f}%{x['exits']:>6}"
              f"{x['pnl']:>+10.2f}{x['avg_win']:>+9.2f}{x['avg_loss']:>+10.2f}")
    if len(rows) > top:
        print(f"... {len(rows) - top} more")
    return rows[0]["name"] if rows and rows[0]["trades"] else None


def breakdown(title, trades):
    """P&L by hour of day (New York time) and by coin."""
    if not trades:
        return
    by_hour, by_coin = defaultdict(list), defaultdict(list)
    for t in trades:
        ct = bot.parse_time(t.get("close_time"))
        if ct:
            by_hour[ct.astimezone(ET).hour].append(t)
        by_coin[t.get("series", "?")].append(t)
    print(f"\n--- {title}: by time of day (New York) ---")
    print(f"{'hour':<10}{'trades':>7}{'win %':>7}{'P&L':>10}")
    for h in sorted(by_hour):
        ts = by_hour[h]
        w = sum(x["pnl"] > 0 for x in ts)
        label = datetime(2000, 1, 1, h).strftime("%I%p").lstrip("0")
        print(f"{label:<10}{len(ts):>7}{100*w/len(ts):>6.0f}%{sum(x['pnl'] for x in ts):>+10.2f}")
    print(f"\n--- {title}: by coin ---")
    for c, ts in sorted(by_coin.items()):
        w = sum(x["pnl"] > 0 for x in ts)
        print(f"{c:<10}{len(ts):>7}{100*w/len(ts):>6.0f}%{sum(x['pnl'] for x in ts):>+10.2f}")


def market_hours(markets):
    """How many recorded markets per hour ever offered a side at 81-95c in the last 3 min."""
    tot, qual = defaultdict(int), defaultdict(int)
    for rows, res, info in markets.values():
        ct = bot.parse_time(info.get("close_time"))
        if not ct:
            continue
        h = ct.astimezone(ET).hour
        tot[h] += 1
        if any(30 < r[0] <= 180 and bot.pick_entry(r[1], {"entry_threshold_cents": 81,
                                                          "max_entry_price_cents": 95})[0]
               for r in rows):
            qual[h] += 1
    print("\n--- Markets per hour that gave a trade chance (81-95c in the last 3 min) ---")
    for h in sorted(tot):
        label = datetime(2000, 1, 1, h).strftime("%I%p").lstrip("0")
        print(f"{label:<10}{qual[h]:>4} of {tot[h]:<4}")


def main():
    ap = argparse.ArgumentParser(description="Backtest on recorded Kalshi prices")
    ap.add_argument("--stops", default="none,65,70,75")
    ap.add_argument("--windows", default="180,90,60")
    ap.add_argument("--caps", default="90,95")
    ap.add_argument("--entries", default="81,85")
    ap.add_argument("--holds", default="0,10")
    ap.add_argument("--calms", default="none,15")
    ap.add_argument("--models", default="none,0.9")
    ap.add_argument("--dog-max", default="10,15")
    ap.add_argument("--dog-swing", default="20,30")
    ap.add_argument("--dog-tp", default="none,2,3,4,5,6,8,50c,80c",
                    help="take profit: a multiple (3 = 3x entry) or a price (50c)")
    ap.add_argument("--pred-prob", default="0.75,0.85")
    ap.add_argument("--pred-edge", default="5,10")
    ap.add_argument("--series", help="only these coins, e.g. KXBTC15M,KXETH15M")
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--trades", help="list every trade for one rule name")
    ap.add_argument("--data", default=os.path.join(HERE, "data", "prices"))
    a = ap.parse_args()

    markets = load(a.data, a.series.split(",") if a.series else None)
    if not markets:
        print("No recorded markets with results yet. Let the bot run for a while first.")
        return
    has_model = any(r[2] is not None for rows, _, _ in markets.values() for r in rows)
    print(f"\nReplaying {len(markets)} markets, $100 per trade, fees included"
          + ("" if has_model else "  (no coin-price data recorded yet: model rules skipped)"))

    models = parse_list(a.models, True) if has_model else [None]
    fav = [{"stop": s, "window": int(w), "cap": c, "entry": e, "hold": h, "calm": cm, "model": md}
           for s, w, c, e, h, cm, md in product(
               parse_list(a.stops, True), parse_list(a.windows), parse_list(a.caps),
               parse_list(a.entries), parse_list(a.holds), parse_list(a.calms, True), models)]
    dog = [{"max": m, "swing": s, "tp": tp, "window": 180, "stop": None}
           for m, s, tp in product(parse_list(a.dog_max), parse_list(a.dog_swing),
                                   parse_tps(a.dog_tp))]
    pred = [{"prob": p, "edge": e, "window": 180, "stop": None}
            for p, e in product(parse_list(a.pred_prob), parse_list(a.pred_edge))] if has_model else []

    fav_res = run_rules(markets, fav, fav_name, favorite_picker)
    dog_res = run_rules(markets, dog, dog_name, underdog_picker)
    pred_res = run_rules(markets, pred, pred_name, predict_picker)

    if a.trades:
        for n, trades in fav_res + dog_res + pred_res:
            if n == a.trades.strip():
                print(f"\n{'close (UTC)':<22}{'coin':<10}{'secs':>5} {'side':>4} {'entry':>6} {'exit':>6} {'how':<13} {'P&L':>8}")
                for t in trades:
                    print(f"{t['close_time']:<22}{t['series']:<10}{t['secs_left']:>5.0f} {t['side']:>4} "
                          f"{t['entry']:>6g} {t['exit']:>6g} {t['how']:<13} {t['pnl']:>+8.2f}")
        return

    best_fav = print_table("Favorite strategies (buy the likely winner)", fav_res, a.top)
    best_dog = print_table("Underdog strategies (buy the cheap side in swingy markets)", dog_res, a.top)
    best_pred = print_table("Predict strategies (coin-price model picks the side)", pred_res, a.top) if pred else None

    market_hours(markets)
    for best, res in ((best_fav, fav_res), (best_dog, dog_res), (best_pred, pred_res)):
        if best:
            breakdown(f"Best: {best}", dict(res)[best])
    print("\nSmall samples lie: trust a result only after a few hundred markets.\n")


if __name__ == "__main__":
    main()
