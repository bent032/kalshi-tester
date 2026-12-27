"""
Backtester: replays the second-by-second prices the bot recorded (data/prices/*.csv.gz)
through every strategy in config.json.

Each strategy starts with $1,000 and bets its normal share (10%) of the cash it has at that
moment, in time order, so bets shrink after losses and money in open trades can't be used twice.
Entries and exits use the same code as the live bot (signals.py).

  python backtest.py                       results, early vs later markets, model accuracy
  python backtest.py --series KXBTC15M     one coin only
  python backtest.py --trades wait_10s     list one strategy's trades

Two corrections, both measured on the live round 1 trades (Dec 21-24):
  - Prices are saved once a second, but the live bot looks more often and catches quick dips in
    between. DIP is the chance per second of such a hidden dip when the price is close to a limit.
    Strategies it affects are replayed RUNS times and the middle result is shown.
  - SLIP is how much worse real order-book fills were than the best listed price.
"""
import argparse
import csv
import glob
import gzip
import math
import multiprocessing
import os
import random
from collections import defaultdict
from datetime import datetime, timezone

import bot
import signals as sig

HERE = os.path.dirname(os.path.abspath(__file__))
START, RUNS = 1000.0, 20


def dip_chance(cents_away):
    return 0.21 if cents_away < 2 else 0.063 if cents_away < 5 else 0.0


HIDDEN_STOP_FILL = 1.7      # a stop hit between saved prices sold this far below the stop


def buy_slip(price):
    return 0.3 if price <= 5 else 0.22 if price <= 15 else 0.39 if price <= 50 else 0.09


def sell_slip(price):
    return 0.2 if price <= 50 else 0.08 if price <= 80 else 0.02


def num(x):
    return float(x) if x not in (None, "", "None") else None


def load(prices_dir, series=None):
    """{ticker: (rows, result, info)}
    rows = [(seconds_left, quote, model_p, spot, target)], most time left first."""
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
                    if series and r["series"] not in series:
                        continue
                    if r.get("live") == "0":
                        continue   # never backtest on the 15-second-old summary prices
                    ticks[r["ticker"]].append((
                        float(r["seconds_left"]),
                        {k: num(r[k]) for k in ("yes_bid", "yes_ask", "no_bid", "no_ask")},
                        num(r.get("model_p")), num(r.get("spot")), num(r.get("target"))))
        except (EOFError, OSError):
            pass  # a run that was cancelled mid-write: keep what was read
    ended = {(r["series"], bot.parse_time(r["close_time"]).timestamp()): r["result"] for r in results.values()}
    markets = {}
    for t, rows in ticks.items():
        if t in results:
            rows.sort(key=lambda x: -x[0])
            s, close = results[t]["series"], results[t]["close_time"]
            t0 = bot.parse_time(close).timestamp()
            markets[t] = (rows, results[t]["result"],
                          {"series": s, "close_time": close,
                           "prev_results": [ended.get((s, t0 - 900 * k)) for k in range(1, 6)]})
    return markets


def mid(q):
    yb, ya = q.get("yes_bid"), q.get("yes_ask")
    if yb is not None and ya is not None:
        return (yb + ya) / 2
    return ya if ya is not None else yb


_SWING = {}


def swing(rows, i, lookback=60):
    """How far the Yes price moved (high minus low) in the `lookback` seconds before rows[i].
    Worked out once per market (sliding window) and reused by every rule."""
    key = id(rows)
    arr = _SWING.get(key)
    if arr is None or len(arr) != len(rows):
        from collections import deque
        arr, hi, lo, start = [], deque(), deque(), 0
        mids = [mid(r[1]) for r in rows]
        for j, r in enumerate(rows):
            m = mids[j]
            if m is not None:
                while hi and mids[hi[-1]] <= m:
                    hi.pop()
                hi.append(j)
                while lo and mids[lo[-1]] >= m:
                    lo.pop()
                lo.append(j)
            while rows[start][0] - r[0] > lookback:
                start += 1
            while hi and hi[0] < start:
                hi.popleft()
            while lo and lo[0] < start:
                lo.popleft()
            arr.append(mids[hi[0]] - mids[lo[0]] if hi and lo else 0)
        _SWING[key] = arr
    return arr[i]


def model_p(row):
    return row[2] if len(row) > 2 else None



# ----------------------------------------------------------------------------
# One strategy in one market
# ----------------------------------------------------------------------------

def info_at(rows, i, cfg, cache):
    """What the live bot would have known at rows[i]."""
    if i not in cache:
        cache[i] = {"model_p": model_p(rows[i]), "swing": swing(rows, i), "line_z": None,
                    "prev_results": cache.get("prev_results")}
    if cfg.get("min_line_distance") and cache[i]["line_z"] is None and len(rows[i]) > 4:
        hist = [(-r[0], r[3]) for r in rows[max(0, i - 320):i + 1] if r[3]]
        cache[i]["line_z"] = sig.line_distance(hist, rows[i][4], 0, -rows[i][0])
    if cfg.get("adaptive") and "jump_z" not in cache[i]:
        hist = [(-r[0], r[3]) for r in rows[max(0, i - 320):i + 1] if len(r) > 3 and r[3]]
        cache[i]["jump_z"] = sig.jump_z(hist, -rows[i][0])
    return cache[i]


def simulate(rows, result, cfg, rng=None, cache=None, close=None):
    """The trade this strategy makes in this market, or None. rng=None: no hidden-dip correction."""
    cache = {} if cache is None else cache
    held, i, base = {}, 0, cfg
    close_dt = close and datetime.fromtimestamp(close, timezone.utc)
    close = close or 0.0
    window, cutoff = cfg["entry_window_seconds"], cfg["entry_cutoff_seconds"]
    while i < len(rows) and rows[i][0] > window:
        i += 1
    side = None
    while i < len(rows) and rows[i][0] > cutoff:
        secs, q = rows[i][0], rows[i][1]
        info = info_at(rows, i, cfg, cache)
        cfg = sig.adapt(base, q, info, close_dt)
        side, _, stake = sig.decide(cfg, q, info, bot.pick_entry)
        if rng and cfg.get("hold_seconds"):
            raw = bot.pick_entry(q, cfg)[0]
            if raw and rng.random() < dip_chance(q[f"{raw}_ask"] - cfg["entry_threshold_cents"]):
                held.clear()                     # dipped out of range between two saved prices
        if sig.extra_filter(cfg, held, "m", side, q, info, -secs, bot.pick_entry):
            side = None
        if side:
            break
        i += 1
    if not side:
        return None
    entry, entry_secs = rows[i][1][f"{side}_ask"], rows[i][0]
    stop = sig.stop_price(cfg, entry)
    pos = {"side": side, "entry_cents": entry, "stop_cents": stop}
    how, exit_px, exit_secs = None, None, -10     # settles about 10s after the close
    for j in range(i + 1, len(rows)):
        secs, q = rows[j][0], rows[j][1]
        bid = q.get(f"{side}_bid")
        ex = sig.exit_signal(cfg, pos, q, {"model_p": model_p(rows[j])}, entry_secs - secs)
        if ex:
            how, exit_px, exit_secs = ex[0], bid, secs
        elif rng and stop and bid is not None and rng.random() < dip_chance(bid - stop):
            how, exit_px, exit_secs = "stop_loss", stop - HIDDEN_STOP_FILL, secs
        if how:
            break
    if how is None:
        won = result == side
        how, exit_px = ("settled_win", 100) if won else ("settled_loss", 0)
    return {"side": side, "entry": entry, "exit": exit_px, "how": how, "secs_left": entry_secs,
            "stake": stake, "opened": close - entry_secs, "closed": close - exit_secs}


# ----------------------------------------------------------------------------
# The account: every trade in time order from one balance
# ----------------------------------------------------------------------------

def replay(trades, cfg, start=START, max_bet=None):
    """Bets `stake` of the cash left at that moment. Fills in each trade's pnl and bet size."""
    events = sorted([(t["opened"], 1, k) for k, t in enumerate(trades)]
                    + [(t["closed"], 0, k) for k, t in enumerate(trades)])
    cash = peak = start
    fee, open_, done, drop = cfg["taker_fee_rate"], {}, [], 0.0
    for _, opening, k in events:
        t = trades[k]
        if opening:
            px = min(99, t["entry"] + buy_slip(t["entry"]))
            n = bot.contracts_for(cash, t["stake"], px)
            if max_bet:
                n = min(n, int(max_bet / (px / 100)))
            if n < 1:
                continue
            cost = n * px / 100 + bot.taker_fee(n, px, fee)
            cash -= cost
            open_[k] = (n, cost)
        elif k in open_:
            n, cost = open_.pop(k)
            if t["how"].startswith("settled"):
                got = n * t["exit"] / 100
            else:
                px = max(1, t["exit"] - sell_slip(t["exit"]))
                got = n * px / 100 - bot.taker_fee(n, px, fee)
            cash += got
            done.append(dict(t, pnl=got - cost, bet=cost, balance=cash))
            worth = cash + sum(c for _, c in open_.values())
            peak = max(peak, worth)
            drop = max(drop, (peak - worth) / peak)
    return {"end": cash, "trades": done, "drop": 100 * drop,
            "win": 100 * sum(t["pnl"] > 0 for t in done) / len(done) if done else 0.0}


def run_strategy(markets, cfg, keep=lambda info: True, caches=None):
    """Middle result over RUNS replays (one is enough if hidden dips can't matter)."""
    random_dips = bool(cfg.get("stop_loss_cents") or cfg.get("hold_seconds"))
    caches = defaultdict(dict) if caches is None else caches
    out = []
    for run in range(RUNS if random_dips else 1):
        rng = random.Random(run) if random_dips else None
        trades = []
        for t, (rows, result, info) in markets.items():
            if not keep(info) or info["series"] not in cfg["series"]:
                continue
            caches[t]["prev_results"] = info["prev_results"]
            close = bot.parse_time(info["close_time"])
            if sig.in_skip_window(close, cfg.get("skip_times_et")):
                continue
            tr = simulate(rows, result, cfg, rng, caches[t], close.timestamp())
            if tr:
                trades.append(dict(tr, ticker=t, **info))
        out.append(replay(trades, cfg))
    return sorted(out, key=lambda r: r["end"])[len(out) // 2]


def calibration(markets):
    """When the model (or Kalshi's price) says X% for YES, how often does YES really win?"""
    snaps = []
    for rows, res, _ in markets.values():
        for target in (120, 60):
            best = min(rows, key=lambda r: abs(r[0] - target))
            if abs(best[0] - target) <= 3:
                snaps.append((model_p(best), mid(best[1]), 1 if res == "yes" else 0))
    with_model = [s for s in snaps if s[0] is not None and s[1] is not None]
    print("\n=== MODEL ACCURACY (snapshots at 2:00 and 1:00 left) ===")
    if not with_model:
        print("No coin-price model data recorded yet.")
        return
    print(f"{'says YES':<12}{'model: count':>13}{'YES won':>9}{'   Kalshi: count':>17}{'YES won':>9}")
    for lo in range(0, 100, 10):
        hi = lo + 10
        m = [y for p, k, y in with_model if lo <= p * 100 < hi or (hi == 100 and p == 1)]
        k = [y for p, k, y in with_model if lo <= k < hi or (hi == 100 and k == 100)]
        fm = f"{100*sum(m)/len(m):.0f}%" if m else "-"
        fk = f"{100*sum(k)/len(k):.0f}%" if k else "-"
        print(f"{lo:>3}-{hi:<3}%    {len(m):>13}{fm:>9}{len(k):>17}{fk:>9}")
    bm = sum((p - y) ** 2 for p, k, y in with_model) / len(with_model)
    bk = sum((k / 100 - y) ** 2 for p, k, y in with_model) / len(with_model)
    print(f"Error score (lower = more accurate): model {bm:.4f}, Kalshi price {bk:.4f}")
    print("A good model: 'YES won' lands close to the range on the left. "
          + ("The model beats Kalshi's price." if bm < bk else "Kalshi's price is still more accurate."))



def full_early_late(cfg):
    """Results on all markets, the early 60% and the later 40% (runs in a worker process)."""
    markets, split = WORK
    caches = defaultdict(dict)
    return (cfg["name"], run_strategy(markets, cfg, caches=caches),
            run_strategy(markets, cfg, lambda i: i["close_time"] < split, caches),
            run_strategy(markets, cfg, lambda i: i["close_time"] >= split, caches))


def main():
    global WORK
    ap = argparse.ArgumentParser(description="Backtest on recorded Kalshi prices")
    ap.add_argument("--series", help="only these coins, e.g. KXBTC15M,KXETH15M")
    ap.add_argument("--trades", help="list every trade for one strategy")
    ap.add_argument("--top", type=int, default=99, help="show only the best N")
    ap.add_argument("--data", default=os.path.join(HERE, "data", "prices"))
    a = ap.parse_args()

    base = bot.load_config()
    cfgs = bot.build_strategies(base)
    # not supported here: lag and BTC-follow versions, resting limit orders
    cfgs = [c for c in cfgs if c["mode"] in ("favorite", "predict", "underdog", "streak") and not c["limit_improve_cents"]]
    markets = load(a.data, a.series.split(",") if a.series else None)
    if not markets:
        print("No recorded markets with results yet. Let the bot run for a while first.")
        return
    if a.trades:
        for c in cfgs:
            if c["name"] == a.trades:
                print(f"\n{'close (UTC)':<22}{'coin':<10}{'secs':>5}{'side':>5}{'entry':>7}{'exit':>7} {'how':<14}{'bet':>9}{'P&L':>9}{'balance':>10}")
                for t in run_strategy(markets, c)["trades"]:
                    print(f"{t['close_time']:<22}{t['series']:<10}{t['secs_left']:>5.0f}{t['side']:>5}{t['entry']:>7g}"
                          f"{t['exit']:>7g} {t['how']:<14}{t['bet']:>9.2f}{t['pnl']:>+9.2f}{t['balance']:>10.2f}")
        return

    closes = sorted({info["close_time"] for _, _, info in markets.values()})
    split = closes[int(len(closes) * 0.6)]
    WORK = markets, split
    with multiprocessing.get_context("fork").Pool() as pool:     # one strategy per CPU core
        rows = pool.map(full_early_late, cfgs, chunksize=1)
    rows.sort(key=lambda r: -r[1]["end"])
    print(f"\n=== BACKTEST: {len(markets)} recorded markets, ${START:,.0f} start, bets are a share of the balance, fees included ===")
    print(f"{'strategy':<18}{'trades':>7}{'win %':>7}{'end balance':>13}{'biggest drop':>14}{'early 60%':>11}{'later 40%':>11}")
    for name, r, early, later in rows[:a.top]:
        print(f"{name:<18}{len(r['trades']):>7}{r['win']:>6.0f}%{r['end']:>13,.2f}{r['drop']:>13.0f}%"
              f"{early['end']:>11,.0f}{later['end']:>11,.0f}")
    print("early / later: the same strategy starting from $1,000 on only the first 60% or last 40% of the time.")
    print("Honest check: these strategies were picked using the Dec 21-25 markets, so only markets recorded")
    print("after that are a fair test. Even corrected, this tends to come out higher than live trading.")
    calibration(markets)
    print()


if __name__ == "__main__":
    main()
