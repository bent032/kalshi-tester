"""
Backtester: replays the second-by-second prices the bot recorded
(data/prices/*.csv.gz) through many rule combinations at once.

Every combination trades the same recorded markets with a flat $100 per
trade (fees included), so the results compare fairly.

  python backtest.py                    everything (tables, honest check, model accuracy, times of day)
  python backtest.py --top 40           show more rows
  python backtest.py --series KXBTC15M  one coin only
  python backtest.py --trades "<rule name from a table>"   list that rule's trades

Tables:
  Favorite   the original idea: buy the likely winner. stop / win (seconds left) /
             cap / entry / hold (must stay qualified N s) / calm (skip if swung > N c
             in the last minute) / model (only if the coin-price model agrees).
  Slippage   the same entry with different exits (price stop, model stop, none) and
             market vs limit entry.
  Underdog   buy the cheap side in swingy markets; tp = 2x..8x or a fixed price.
  Predict    the coin-price model picks the side when Kalshi's price looks wrong.
  Lag        the coin just jumped and Kalshi hasn't caught up: hold, or scalp out.

Honest check: picks the best rules using only the EARLIER 60% of markets,
then shows how those same rules did on the LATER 40% they never saw.
"""
import argparse
import bisect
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
import signals as sig

HERE = os.path.dirname(os.path.abspath(__file__))
ET = ZoneInfo("America/New_York")
FEE, STAKE, CUTOFF, COOLDOWN = 0.07, 100.0, 30, 10


def num(x):
    return float(x) if x not in (None, "", "None") else None


def load(prices_dir, series=None):
    """{ticker: (rows, result, info)}
    rows = [(seconds_left, quote, model_p, spot)], most time left first."""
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
                        num(r.get("model_p")), num(r.get("spot"))))
        except (EOFError, OSError):
            pass  # a run that was cancelled mid-write: keep what was read
    markets = {}
    for t, rows in ticks.items():
        if t in results:
            rows.sort(key=lambda x: -x[0])
            markets[t] = (rows, results[t]["result"],
                          {"series": results[t]["series"], "close_time": results[t]["close_time"]})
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
# Entry pickers: given rows[i], return a side or None
# ----------------------------------------------------------------------------

def favorite_picker(rule):
    cfg = {"entry_threshold_cents": rule["entry"], "max_entry_price_cents": rule["cap"]}
    hold, calm, need = rule.get("hold", 0), rule.get("calm"), rule.get("model")
    state = {"since": None, "side": None}

    def pick(rows, i):
        secs, q = rows[i][0], rows[i][1]
        ya, na = q.get("yes_ask"), q.get("no_ask")
        if (ya is None or ya < rule["entry"]) and (na is None or na < rule["entry"]):
            s = None   # fast path: nothing qualifies
        else:
            s, _ = bot.pick_entry(q, cfg)
        if s != state["side"]:
            state["since"], state["side"] = (secs, s) if s else (None, None)
        if not s or state["since"] - secs < hold:
            return None
        if calm is not None and swing(rows, i) > calm:
            return None
        if need is not None:
            p = model_p(rows[i])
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
        q, p = rows[i][1], model_p(rows[i])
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


_JUMPZ = {}


def jump_at(rows, i):
    """Coin-price jump score at rows[i] (worked out once per market, shared by all rules)."""
    arr = _JUMPZ.setdefault(id(rows), {})
    if i not in arr:
        if len(rows[i]) < 4 or rows[i][3] is None:
            arr[i] = None
        else:
            hist = [(-r[0], r[3]) for r in rows[max(0, i - 130):i + 1] if len(r) > 3 and r[3]]
            arr[i] = sig.jump_z(hist, -rows[i][0])
    return arr[i]


def lag_picker(rule):
    def pick(rows, i):
        if model_p(rows[i]) is None:
            return None
        z = jump_at(rows, i)
        if z is None or abs(z) < rule["z"]:
            return None
        side = "yes" if z > 0 else "no"
        p = model_p(rows[i])
        sp = p if side == "yes" else 1 - p
        ask = rows[i][1].get(f"{side}_ask")
        if ask is None or not (10 <= ask <= 90) or sp * 100 - ask < rule["gap"]:
            return None
        return side
    return pick


# ----------------------------------------------------------------------------
# Simulation
# ----------------------------------------------------------------------------

def exit_cfg(rule):
    tp = rule.get("tp")
    return {"stop_loss_cents": rule.get("stop") or 0,
            "take_profit_multiple": tp if isinstance(tp, (int, float)) else None,
            "take_profit_cents": float(tp[:-1]) if isinstance(tp, str) else None,
            "scalp_target_cents": rule.get("scalp"), "scalp_stop_cents": rule.get("scalp"),
            "scalp_max_hold_seconds": rule.get("scalp_hold"),
            "model_stop_prob": rule.get("model_stop")}


def simulate_all(rows, result, rule, pick=None):
    """Every trade a rule makes in one market (scalping rules can trade more than once)."""
    pick = pick or favorite_picker(rule)
    xcfg = exit_cfg(rule)
    max_n, limit = int(rule.get("multi", 1)), rule.get("limit")
    secs_desc = [-r[0] for r in rows]
    i = bisect.bisect_left(secs_desc, -rule["window"])   # first row inside the window
    trades = []
    while i < len(rows) and len(trades) < max_n:
        entry_i = side = None
        while i < len(rows):
            if CUTOFF < rows[i][0] <= rule["window"]:
                s = pick(rows, i)
                if s:
                    entry_i, side = i, s
                    break
            i += 1
        if entry_i is None:
            break
        ask = rows[entry_i][1][f"{side}_ask"]
        fee_rate = FEE
        if limit:   # resting order `limit` cents under the ask: fills only if a seller comes down
            want, j, filled = max(1, ask - limit), entry_i + 1, None
            while j < len(rows) and rows[entry_i][0] - rows[j][0] <= 15 and rows[j][0] > CUTOFF:
                a = rows[j][1].get(f"{side}_ask")
                if a is not None and a <= want:
                    filled = j
                    break
                j += 1
            if filled is None:
                break   # one try per market, like the live bot
            entry_i, ask, fee_rate = filled, want, 0.0175
        n = math.floor(STAKE / (ask / 100))
        if n < 1:
            break
        cost = n * ask / 100 + bot.taker_fee(n, ask, fee_rate)
        pos = {"side": side, "entry_cents": ask}
        exit_how = exit_px = None
        exit_fee, exit_i = 0.0, len(rows)
        for j in range(entry_i + 1, len(rows)):
            r = rows[j]
            ex = sig.exit_signal(xcfg, pos, r[1], {"model_p": model_p(r)}, rows[entry_i][0] - r[0])
            if ex:
                exit_how, exit_px, exit_i = ex[0], r[1][f"{side}_bid"], j
                exit_fee = bot.taker_fee(n, exit_px, FEE)
                break
        if exit_how is None:
            won = result == side
            exit_how, exit_px = ("settled_win" if won else "settled_loss"), (100 if won else 0)
        pnl = n * exit_px / 100 - exit_fee - cost
        trades.append({"side": side, "secs_left": rows[entry_i][0], "entry": ask, "exit": exit_px,
                       "how": exit_how, "pnl": round(pnl, 2)})
        # continue after the exit (+ cooldown) for multi-trade rules
        i = exit_i
        while i < len(rows) and rows[exit_i][0] - rows[i][0] < COOLDOWN:
            i += 1
    return trades


def simulate(rows, result, rule, pick=None, **_):
    t = simulate_all(rows, result, dict(rule, multi=1), pick)
    return t[0] if t else None


# ----------------------------------------------------------------------------
# Rule names
# ----------------------------------------------------------------------------

def tp_name(tp):
    return "none" if tp is None else (tp if isinstance(tp, str) else f"{tp:g}x")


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


def slip_name(r):
    ex = (f"modelstop{r['model_stop']:g}" if r.get("model_stop")
          else ("nostop" if r["stop"] is None else f"stop{r['stop']:g}"))
    return f"entry81 cap95 win180 {ex} {'limit-' + format(r['limit'], 'g') + 'c' if r.get('limit') else 'market'}"


def dog_name(r):
    return f"underdog max{r['max']:g} swing{r['swing']:g} tp{tp_name(r['tp'])}"


def pred_name(r):
    return f"predict prob{r['prob']:g} edge{r['edge']:g}"


def lag_name(r):
    ex = f"scalp{r['scalp']:g}c/{r['scalp_hold']:g}s x{r['multi']:g}" if r.get("scalp") else "hold"
    return f"lag z{r['z']:g} gap{r['gap']:g} {ex}"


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


# ----------------------------------------------------------------------------
# Reports
# ----------------------------------------------------------------------------

def run_rules(markets, rules, name_fn, picker_fn):
    out = []
    for r in rules:
        trades = []
        for t, (rows, res, info) in markets.items():
            for tr in simulate_all(rows, res, r, picker_fn(r)):
                tr.update(ticker=t, **info)
                trades.append(tr)
        out.append((name_fn(r), trades))
    return out


def summarize(name, trades):
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    return {"name": name, "trades": len(trades),
            "win": 100 * len(wins) / len(trades) if trades else 0,
            "exits": sum(not t["how"].startswith("settled") for t in trades),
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


def honest_check(results_by_table, split):
    """Choose winners on early markets only, then grade them on later ones."""
    print("\n=== HONEST CHECK: best rules picked on the earlier 60% of markets, "
          "graded on the later 40% they never saw ===")
    print(f"{'rules':<52}{'early P&L':>11}{'later trades':>14}{'later win %':>13}{'later P&L':>11}")
    for title, results in results_by_table:
        scored = []
        for name, trades in results:
            early = [t for t in trades if t["close_time"] < split]
            later = [t for t in trades if t["close_time"] >= split]
            scored.append((sum(t["pnl"] for t in early), name, later))
        scored.sort(key=lambda x: -x[0])
        print(f"-- {title}")
        for e, name, later in scored[:5]:
            w = 100 * sum(t["pnl"] > 0 for t in later) / len(later) if later else 0
            print(f"{name:<52}{e:>+11.2f}{len(later):>14}{w:>12.0f}%{sum(t['pnl'] for t in later):>+11.2f}")
    print("If 'later P&L' is much worse than 'early P&L', the early result was mostly luck.")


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
    print(f"--- {title}: by coin ---")
    for c, ts in sorted(by_coin.items()):
        w = sum(x["pnl"] > 0 for x in ts)
        print(f"{c:<10}{len(ts):>7}{100*w/len(ts):>6.0f}%{sum(x['pnl'] for x in ts):>+10.2f}")


def market_hours(markets):
    """How many recorded markets per hour ever offered a side at 81-95c in the last 3 min."""
    tot, qual = defaultdict(int), defaultdict(int)
    cfg = {"entry_threshold_cents": 81, "max_entry_price_cents": 95}
    for rows, res, info in markets.values():
        ct = bot.parse_time(info.get("close_time"))
        if not ct:
            continue
        h = ct.astimezone(ET).hour
        tot[h] += 1
        if any(30 < r[0] <= 180 and bot.pick_entry(r[1], cfg)[0] for r in rows):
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
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--trades", help="list every trade for one rule name")
    ap.add_argument("--data", default=os.path.join(HERE, "data", "prices"))
    a = ap.parse_args()

    markets = load(a.data, a.series.split(",") if a.series else None)
    if not markets:
        print("No recorded markets with results yet. Let the bot run for a while first.")
        return
    has_model = any(model_p(r) is not None for rows, _, _ in markets.values() for r in rows)
    print(f"\nReplaying {len(markets)} markets, $100 per trade, fees included"
          + ("" if has_model else "  (no coin-price data recorded yet: model rules skipped)"))

    models = parse_list(a.models, True) if has_model else [None]
    fav = [{"stop": s, "window": int(w), "cap": c, "entry": e, "hold": h, "calm": cm, "model": md}
           for s, w, c, e, h, cm, md in product(
               parse_list(a.stops, True), parse_list(a.windows), parse_list(a.caps),
               parse_list(a.entries), parse_list(a.holds), parse_list(a.calms, True), models)]
    slip = [{"stop": st, "model_stop": ms, "limit": lim, "window": 180, "cap": 95, "entry": 81}
            for (st, ms), lim in product(
                [(70, None), (75, None), (None, None)] + ([(None, 0.6), (None, 0.7)] if has_model else []),
                [None, 2])]
    dog = [{"max": m, "swing": s, "tp": tp, "window": 180, "stop": None}
           for m, s, tp in product(parse_list(a.dog_max), parse_list(a.dog_swing), parse_tps(a.dog_tp))]
    pred = [{"prob": p, "edge": e, "window": 180, "stop": None}
            for p, e in product(parse_list(a.pred_prob), parse_list(a.pred_edge))] if has_model else []
    lag = [{"z": z, "gap": g, "window": 840, "stop": None, **ex}
           for z, g, ex in product((3, 4), (5, 8),
                                   ({}, {"scalp": 6, "scalp_hold": 30, "multi": 5},
                                    {"scalp": 4, "scalp_hold": 20, "multi": 5}))] if has_model else []

    tables = [
        ("Favorite strategies (buy the likely winner)", run_rules(markets, fav, fav_name, favorite_picker)),
        ("Slippage tools (same entry, different exits / limit orders)", run_rules(markets, slip, slip_name, favorite_picker)),
        ("Underdog strategies (cheap side in swingy markets)", run_rules(markets, dog, dog_name, underdog_picker)),
    ]
    if pred:
        tables.append(("Predict strategies (model picks the side)", run_rules(markets, pred, pred_name, predict_picker)))
    if lag:
        tables.append(("Lag strategies (coin jumped, Kalshi hasn't caught up)", run_rules(markets, lag, lag_name, lag_picker)))

    if a.trades:
        for _, results in tables:
            for n, trades in results:
                if n == a.trades.strip():
                    print(f"\n{'close (UTC)':<22}{'coin':<10}{'secs':>5} {'side':>4} {'entry':>6} {'exit':>6} {'how':<14} {'P&L':>8}")
                    for t in trades:
                        print(f"{t['close_time']:<22}{t['series']:<10}{t['secs_left']:>5.0f} {t['side']:>4} "
                              f"{t['entry']:>6g} {t['exit']:>6g} {t['how']:<14} {t['pnl']:>+8.2f}")
        return

    bests = [(print_table(title, res, a.top), res) for title, res in tables]

    closes = sorted(info["close_time"] for _, _, info in markets.values())
    if len(closes) >= 20:
        honest_check(tables, closes[int(len(closes) * 0.6)])
    else:
        print("\n(Honest check needs at least 20 markets.)")
    calibration(markets)
    market_hours(markets)
    for best, res in bests:
        if best:
            breakdown(f"Best: {best}", dict(res)[best])
    print("\nSmall samples lie: trust a result only after a few hundred markets.\n")


if __name__ == "__main__":
    main()
