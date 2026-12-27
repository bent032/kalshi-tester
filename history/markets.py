"""
Turns the downloaded files into what paper_bot/backtest.py replays: for every market, Kalshi's
bid and ask, the coin price and the model's odds for each of the last 300 seconds.

Bid and ask come from real trades. Someone buying Yes at 90c means the ask was 90c, someone buying
No at 11c means the Yes bid was 89c. A side without a new trade keeps its last price, but never
more than MAX_SPREAD away from the side that did trade.
"""
import csv
import glob
import gzip
import math
import os
from datetime import datetime, timedelta, timezone

import numpy as np

COINS = {"KXBTC15M": "BTC", "KXETH15M": "ETH", "KXSOL15M": "SOL"}
MAX_SPREAD = 2.0
CLAMP = 0.02
# The live model reads Coinbase, which jumps around by a different amount than Binance. These bring the
# odds here in line with the odds the live bot recorded on the same markets.
MOVE_SCALE = {"BTC": 0.93, "ETH": 1.35, "SOL": 1.1}
_coins = {}


def read(path):
    with gzip.open(path, "rt", newline="") as f:
        return list(csv.DictReader(f))


def epoch(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def coin_day(root, coin, day):
    key = coin, day
    if key not in _coins:
        path = os.path.join(root, "coins", coin, f"{day}.csv.gz")
        if not os.path.exists(path):
            return None
        if len(_coins) > 6:
            _coins.clear()
        with gzip.open(path, "rt") as f:
            _coins[key] = np.array([float(x) if x else np.nan for x in f.read().split("\n")[:86400]])
    return _coins[key]


def coin_prices(root, coin, start, end):
    """Last price of every second from `start` up to (not including) `end`, gaps filled forward."""
    out, t = [], start
    while t < end:
        d = datetime.fromtimestamp(t, timezone.utc)
        midnight = int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())
        a = coin_day(root, coin, d.date())
        if a is None:
            return None
        stop = min(end, midnight + 86400)
        out.append(a[t - midnight:stop - midnight])
        t = stop
    p = np.concatenate(out)
    ok = ~np.isnan(p)
    if not ok[0] or ok.mean() < 0.9:
        return None
    return p[np.maximum.accumulate(np.where(ok, np.arange(len(p)), 0))]


def model(prices, target, scale=1.0, last=300):
    """signals.model_prob_yes for every second of the last `last` seconds at once.
    prices: one a second, ending at the close. Item k is the odds with last - k seconds left."""
    from statistics import NormalDist
    cdf = NormalDist().cdf
    n = len(prices)
    sq = np.concatenate([[0, 0], np.cumsum(np.diff(np.log(prices)) ** 2)])      # sq[i]: moves up to price i-1
    total = np.concatenate([[0], np.cumsum(prices)])
    out = []
    for left in range(last, 0, -1):
        i = n - left                                   # prices[:i] are known
        spot = prices[i - 1]
        lo = max(0, i - 300)
        sigma = max(math.sqrt((sq[i] - sq[lo + 1]) / max(1, i - 1 - lo)), 2e-5) * spot * scale
        if left >= 60:
            mean, var = spot, sigma ** 2 * (left - 60 + 20)
        else:
            seen = n - 60
            seen_mean = (total[i] - total[seen]) / (i - seen) if i > seen else spot
            mean = ((60 - left) * seen_mean + left * spot) / 60
            var = (left / 60) ** 2 * sigma ** 2 * left / 3
        out.append(min(1 - CLAMP, max(CLAMP, cdf((mean - target) / math.sqrt(var)))))
    return out


def quotes(trades, last=300):
    """[(yes bid, yes ask)] at each second from `last` - 1 seconds left down to 0."""
    by = {int(r["left"]): r for r in trades}
    bid = ask = None
    out = []
    for left in range(last - 1, -1, -1):
        r = by.get(left)
        if r:
            a = float(r["ask_last"]) if r["ask_last"] else None
            b = float(r["bid_last"]) if r["bid_last"] else None
            tick = 0.1 if (a or b) > 90 or (a or b) < 10 else 1.0
            if a is not None and b is not None:
                ask, bid = max(a, b), min(a, b)
                if ask == bid:
                    bid = round(ask - tick, 1)
            elif a is not None:
                ask = a
                if bid is not None:
                    bid = min(max(bid, a - MAX_SPREAD), round(a - tick, 1))
            else:
                bid = b
                if ask is not None:
                    ask = max(min(ask, b + MAX_SPREAD), round(b + tick, 1))
        out.append((bid, ask))
    return out


def load_day(root, series, day):
    """{ticker: (rows, result, info)} like backtest.load, for one coin and one UTC day."""
    path = os.path.join(root, "last5", series, f"{day}.csv.gz")
    if not os.path.exists(path):
        return {}
    trades = {}
    for r in read(path):
        trades.setdefault(r["ticker"], []).append(r)
    out = {}
    for m in read(os.path.join(root, "markets", f"{day}.csv.gz")):
        if m["series"] != series or m["ticker"] not in trades or not m["target"]:
            continue
        close, target = epoch(m["close_time"]), float(m["target"])
        p = coin_prices(root, COINS[series], close - 960, close)
        odds = [None] * 300
        if p is not None and target > 0:
            # Binance and Kalshi's index sit a little apart. The target is the index's average over
            # the minute before the market opened, so compare it with Binance in that same minute.
            p = p * (target / p[:60].mean())
            odds = model(p, target, MOVE_SCALE[COINS[series]])
        rows = []
        for k, (bid, ask) in enumerate(quotes(trades[m["ticker"]])):
            left = 299 - k
            spot = None if p is None else float(p[len(p) - left - 1])
            q = {"yes_bid": bid, "yes_ask": ask, "no_bid": None if ask is None else round(100 - ask, 1),
                 "no_ask": None if bid is None else round(100 - bid, 1)}
            # with `left` seconds to go, prices up to that moment are known
            rows.append((float(left), q, odds[k + 1] if k < 299 else odds[k], spot, target))
        out[m["ticker"]] = (rows, m["result"],
                            {"series": series, "close_time": m["close_time"], "prev_results": [None] * 5})
    return out


def days(root, series):
    return sorted(os.path.basename(p)[:10] for p in glob.glob(os.path.join(root, "last5", series, "*.csv.gz")))
