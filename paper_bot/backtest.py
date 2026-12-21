"""
Backtester: replays the second-by-second prices the bot recorded
(data/prices/*.csv.gz) through many rule combinations at once.

Every combination trades the same recorded markets with a flat $100 per
trade (fees included), so the results compare fairly.

  python backtest.py                         default grid (stops x windows x caps)
  python backtest.py --stops 65,70,75,none   only these stop losses
  python backtest.py --windows 180,90 --caps 95 --entries 81,85
  python backtest.py --top 50                show more rows
  python backtest.py --holds 0,5,10,20 --calms none,10,15,25
  python backtest.py --series KXBTC15M          one coin only
  python backtest.py --trades "stop70 win90 cap95 entry81"   list one combo's trades

hold = price must stay qualified this many seconds before buying (filters spikes)
calm = skip the market if the price swung more than this many cents in the last 60s

Rules match the live bot: buy the first second the Yes or No ask is
>= entry and <= cap, with "window" seconds or less left and more than
30 seconds left. One trade per market. Sell at the bid if it drops below
the stop, otherwise hold until the market ends.
"""
import argparse
import csv
import glob
import gzip
import math
import os
from collections import defaultdict
from itertools import product

import bot

HERE = os.path.dirname(os.path.abspath(__file__))


def num(x):
    return float(x) if x not in (None, "", "None") else None


def load(prices_dir, series=None):
    results = {}
    rpath = os.path.join(prices_dir, "results.csv")
    if os.path.exists(rpath):
        with open(rpath) as f:
            for r in csv.DictReader(f):
                results[r["ticker"]] = r["result"]
    ticks = defaultdict(list)
    for path in sorted(glob.glob(os.path.join(prices_dir, "prices_*.csv.gz"))):
        try:
            with gzip.open(path, "rt", newline="") as f:
                for r in csv.DictReader(f):
                    if float(r["seconds_left"]) > 300 or (series and r["series"] not in series):
                        continue
                    ticks[r["ticker"]].append((
                        float(r["seconds_left"]),
                        {k: num(r[k]) for k in ("yes_bid", "yes_ask", "no_bid", "no_ask")}))
        except (EOFError, OSError):
            pass  # a run that was cancelled mid-write: keep what was read
    markets = {}
    for t, rows in ticks.items():
        if t in results:
            rows.sort(key=lambda x: -x[0])   # most time left first
            markets[t] = (rows, results[t])
    return markets


def simulate(rows, result, rule, fee_rate=0.07, stake=100.0, cutoff=30):
    """Returns a trade dict or None if the rule never entered this market."""
    entry_i = side = None
    cfg = {"entry_threshold_cents": rule["entry"], "max_entry_price_cents": rule["cap"]}
    hold, calm = rule.get("hold", 0), rule.get("calm")
    since_secs = since_side = None
    for i, (secs, q) in enumerate(rows):
        if not (cutoff < secs <= rule["window"]):
            since_secs = since_side = None
            continue
        s, _ = bot.pick_entry(q, cfg)
        if s != since_side:                    # qualification started, changed or stopped
            since_secs, since_side = (secs, s) if s else (None, None)
        if not s or since_secs - secs < hold:  # not qualified long enough yet
            continue
        if calm is not None and swing(rows, i) > calm:
            continue                           # price moved too much in the last 60s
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
    if rule["stop"] is not None:
        for secs, q in rows[entry_i + 1:]:
            bid = q.get(f"{side}_bid")
            if bid is not None and bid < rule["stop"]:
                exit_how, exit_px = "stop_loss", bid
                exit_fee = bot.taker_fee(n, bid, fee_rate)
                break
    if exit_how is None:
        won = result == side
        exit_how, exit_px = ("settled_win" if won else "settled_loss"), (100 if won else 0)
    pnl = n * exit_px / 100 - exit_fee - cost
    return {"side": side, "secs_left": rows[entry_i][0], "entry": ask, "exit": exit_px,
            "how": exit_how, "pnl": round(pnl, 2)}


def swing(rows, i, lookback=60):
    """How far the Yes price moved (high minus low) in the `lookback` seconds before rows[i]."""
    now = rows[i][0]
    vals = []
    for secs, q in rows[max(0, i - lookback * 2):i + 1]:
        if secs - now <= lookback:
            mid = q.get("yes_ask") if q.get("yes_bid") is None else (
                q["yes_bid"] if q.get("yes_ask") is None else (q["yes_bid"] + q["yes_ask"]) / 2)
            if mid is not None:
                vals.append(mid)
    return max(vals) - min(vals) if vals else 0


def rule_name(r):
    stop = "nostop" if r["stop"] is None else f"stop{r['stop']:g}"
    name = f"{stop} win{r['window']} cap{r['cap']:g} entry{r['entry']:g}"
    if r.get("hold"):
        name += f" hold{r['hold']:g}"
    if r.get("calm") is not None:
        name += f" calm{r['calm']:g}"
    return name


def parse_list(s, allow_none=False):
    out = []
    for x in s.split(","):
        x = x.strip().lower()
        out.append(None if allow_none and x in ("none", "no", "0") else float(x))
    return out


def main():
    ap = argparse.ArgumentParser(description="Backtest on recorded Kalshi prices")
    ap.add_argument("--stops", default="none,65,70,75")
    ap.add_argument("--windows", default="180,90,60")
    ap.add_argument("--caps", default="90,95")
    ap.add_argument("--entries", default="81,85")
    ap.add_argument("--holds", default="0,10", help="seconds the price must stay qualified before buying")
    ap.add_argument("--calms", default="none,15", help="skip if the price swung more than this (c) in the last 60s")
    ap.add_argument("--series", help="only these coins, e.g. KXBTC15M,KXETH15M")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--trades", help="list every trade for one combo, e.g. 'stop70 win90 cap95 entry81'")
    ap.add_argument("--data", default=os.path.join(HERE, "data", "prices"))
    a = ap.parse_args()

    markets = load(a.data, a.series.split(",") if a.series else None)
    if not markets:
        print("No recorded markets with results yet. Let the bot run for a while first.")
        return
    secs = sum(len(r) for r, _ in markets.values())
    print(f"\nReplaying {len(markets)} markets ({secs:,} price snapshots), $100 per trade, fees included\n")

    rules = [{"stop": s, "window": int(w), "cap": c, "entry": e, "hold": h, "calm": cm}
             for s, w, c, e, h, cm in product(
                 parse_list(a.stops, True), parse_list(a.windows), parse_list(a.caps),
                 parse_list(a.entries), parse_list(a.holds), parse_list(a.calms, True))]
    rows = []
    for r in rules:
        trades = [t for t in (simulate(rw, res, r) for rw, res in markets.values()) if t]
        name = rule_name(r)
        if a.trades and a.trades.strip() == name:
            print(f"{'secs left':>9} {'side':>4} {'entry':>6} {'exit':>6} {'how':<13} {'P&L':>8}")
            for t in trades:
                print(f"{t['secs_left']:>9.0f} {t['side']:>4} {t['entry']:>6g} {t['exit']:>6g} "
                      f"{t['how']:<13} {t['pnl']:>+8.2f}")
            print()
        wins = [t for t in trades if t["pnl"] > 0]
        losses = [t for t in trades if t["pnl"] <= 0]
        rows.append({
            "name": name, "trades": len(trades),
            "win": 100 * len(wins) / len(trades) if trades else 0,
            "stops": sum(t["how"] == "stop_loss" for t in trades),
            "pnl": sum(t["pnl"] for t in trades),
            "avg_win": sum(t["pnl"] for t in wins) / len(wins) if wins else 0,
            "avg_loss": sum(t["pnl"] for t in losses) / len(losses) if losses else 0,
        })
    rows.sort(key=lambda x: -x["pnl"])
    print(f"{'rules':<46}{'trades':>7}{'win %':>7}{'stops':>6}{'P&L':>10}{'avg win':>9}{'avg loss':>10}")
    for x in rows[:a.top]:
        print(f"{x['name']:<46}{x['trades']:>7}{x['win']:>6.0f}%{x['stops']:>6}"
              f"{x['pnl']:>+10.2f}{x['avg_win']:>+9.2f}{x['avg_loss']:>+10.2f}")
    if len(rows) > a.top:
        print(f"... {len(rows) - a.top} more (use --top {len(rows)})")
    print("\nSmall samples lie: trust a result only after a few hundred markets.\n")


if __name__ == "__main__":
    main()
