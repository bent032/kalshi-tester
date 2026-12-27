"""
Backtests the strats in paper_bot/config.json on the downloaded history (see README.md).

  python backtest_history.py --data DIR                      all strats, all days
  python backtest_history.py --data DIR --strats wait_10s,adaptive --series KXBTC15M --from 2026-12-01

Uses the live bot's own rules and paper_bot/backtest.py's fees, slippage and hidden-dip corrections.
Each strat starts with $1,000 and bets its share of the cash it has at that moment. Nothing stops at
100 trades here. A bet is never bigger than --max-bet, because the order book can't fill huge orders.
"""
import argparse
import csv
import hashlib
import json
import os
import pickle
import random
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "paper_bot")]
import backtest as B   # noqa: E402
import bot             # noqa: E402
import markets as H    # noqa: E402


CACHE = None       # folder for finished days, so more days can be added without starting over


def one_day(job):
    """Every trade of every strat in one coin's markets of one day: {(strat, run): [trades]}"""
    root, series, day, cfgs, runs = job
    saved = None
    if CACHE:
        key = json.dumps([series, day, cfgs, runs], sort_keys=True).encode()
        saved = os.path.join(CACHE, hashlib.md5(key).hexdigest() + ".pkl")
        if os.path.exists(saved):
            with open(saved, "rb") as f:
                return pickle.load(f)
    out = defaultdict(list)
    markets = H.load_day(root, series, day)
    B._SWING.clear()
    for ticker, (rows, result, info) in markets.items():
        cache = {}
        close = bot.parse_time(info["close_time"])
        for cfg in cfgs:
            if series not in cfg["series"] or B.sig.in_skip_window(close, cfg.get("skip_times_et")):
                continue
            dips = cfg.get("stop_loss_cents") or cfg.get("hold_seconds")
            for run in range(runs):
                tr = B.simulate(rows, result, cfg, random.Random(f"{ticker}{run}") if dips else None,
                                cache, close.timestamp())
                if tr:
                    out[cfg["name"], run].append(dict(tr, ticker=ticker, **info))
    done = len(markets), dict(out)
    if saved:
        with open(saved, "wb") as f:
            pickle.dump(done, f)
    return done


def simulate_all(root, cfgs, jobs, runs, workers=None):
    trades, n = defaultdict(list), 0
    with ProcessPoolExecutor(workers) as pool:
        for count, part in pool.map(one_day, [(root, s, d, cfgs, runs) for s, d in jobs]):
            n += count
            for k, v in part.items():
                trades[k] += v
    return n, trades


def middle(trades, cfg, runs, keep, max_bet):
    """The middle result over the runs."""
    out = [B.replay([dict(t) for t in trades.get((cfg["name"], r), []) if keep(t)], cfg, max_bet=max_bet)
           for r in range(runs)]
    return sorted(out, key=lambda r: r["end"])[len(out) // 2]


def main():
    ap = argparse.ArgumentParser(description="Backtest on 3 months of past markets")
    ap.add_argument("--data", required=True)
    ap.add_argument("--strats", help="only these, comma separated")
    ap.add_argument("--series", default="KXBTC15M,KXETH15M,KXSOL15M")
    ap.add_argument("--from", dest="first", default="0")
    ap.add_argument("--to", dest="last", default="9")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--max-bet", type=float, default=500)
    ap.add_argument("--csv", help="also write the table here")
    ap.add_argument("--cache", help="folder to keep finished days in (empty it after changing any code)")
    a = ap.parse_args()
    global CACHE
    CACHE = a.cache
    if CACHE:
        os.makedirs(CACHE, exist_ok=True)
    cfgs = bot.build_strategies(dict(bot.load_config(), data_dir=os.path.join("/tmp", "history_backtest")))
    if a.strats:
        cfgs = [c for c in cfgs if c["name"] in a.strats.split(",")]
    jobs = [(s, d) for s in a.series.split(",") for d in H.days(a.data, s) if a.first <= d <= a.last]
    n, trades = simulate_all(a.data, cfgs, jobs, a.runs)
    months = sorted({d[:7] for _, d in jobs})
    table = []
    for c in cfgs:
        r = middle(trades, c, a.runs, lambda t: True, a.max_bet)
        table.append([c["name"], round(r["end"], 2), len(r["trades"]), round(r["win"], 1), round(r["drop"], 1)]
                     + [round(middle(trades, c, a.runs, lambda t: t["close_time"][:7] == m, a.max_bet)["end"], 2) for m in months])
    table.sort(key=lambda r: -r[1])
    print(f"{n} markets, {len(jobs)} coin-days, {jobs[0][1] if jobs else ''} to {max(d for _, d in jobs)}")
    print(f"{'strat':<21}{'balance':>10}{'trades':>8}{'win %':>7}{'drop %':>8}" + "".join(f"{m:>10}" for m in months))
    for r in table:
        print(f"{r[0]:<21}{r[1]:>10,.0f}{r[2]:>8}{r[3]:>7}{r[4]:>8}" + "".join(f"{x:>10,.0f}" for x in r[5:]))
    if a.csv:
        with open(a.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["strat", "balance", "trades", "win_pct", "biggest_drop_pct"] + [f"{m}_from_1000" for m in months])
            w.writerows(table)


if __name__ == "__main__":
    main()
