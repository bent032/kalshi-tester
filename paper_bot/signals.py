"""
Real coin prices, the price-prediction model, and every strategy's entry decision.

How Kalshi decides a 15-min "up or down" market: YES wins if the coin's
average price over the LAST MINUTE of the window is at or above the target
(the average over the minute before the window opened). The target is the
market's `floor_strike`.

The model watches the live price on Coinbase (Kraken as backup) and asks:
  "Given where the price is now, how much it has been jumping around, and
   which way it has been moving, what are the odds the final-minute average
   ends above the target?"
That gives a YES probability (0-1) we can compare with Kalshi's price.
"""
import json
import math
import re
import time
import urllib.request
from collections import deque

COINS = {"KXBTC15M": "BTC", "KXETH15M": "ETH", "KXSOL15M": "SOL"}


def coin_for(series):
    return COINS.get(series, series[2:5])


# ----------------------------------------------------------------------------
# Live coin prices
# ----------------------------------------------------------------------------

def _get_json(url, timeout=3):
    req = urllib.request.Request(url, headers={"User-Agent": "paper-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def coinbase_price(coin):
    return float(_get_json(f"https://api.exchange.coinbase.com/products/{coin}-USD/ticker")["price"])


def kraken_price(coin):
    pair = {"BTC": "XBTUSD"}.get(coin, f"{coin}USD")
    res = _get_json(f"https://api.kraken.com/0/public/Ticker?pair={pair}")["result"]
    return float(next(iter(res.values()))["c"][0])


class SpotFeed:
    """Latest price per coin + the last 15 minutes of history.
    Never raises: if both exchanges fail, the price is None and the
    model-based strategies simply don't trade that second."""
    def __init__(self, sources=(coinbase_price, kraken_price), ttl=0.9):
        self.sources, self.ttl = list(sources), ttl
        self.hist = {}       # coin -> deque[(epoch, price)]
        self.last = {}       # coin -> (fetched_at, price)
        self.errors = 0

    def get(self, coin, now_epoch):
        hit = self.last.get(coin)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        price = None
        for src in self.sources:
            try:
                price = src(coin)
                break
            except Exception:
                continue
        if price is None:
            self.errors += 1
            return None
        self.last[coin] = (time.time(), price)
        h = self.hist.setdefault(coin, deque(maxlen=1200))
        h.append((now_epoch, price))
        return price

    def history(self, coin):
        return list(self.hist.get(coin, ()))


def target_price(market):
    v = market.get("floor_strike")
    if v not in (None, ""):
        try:
            return float(v)
        except (TypeError, ValueError):
            pass
    for key in ("yes_sub_title", "subtitle", "title"):
        m = re.search(r"\$([\d,]+(?:\.\d+)?)", market.get(key) or "")
        if m:
            return float(m.group(1).replace(",", ""))
    return None


# ----------------------------------------------------------------------------
# The prediction model
# ----------------------------------------------------------------------------

def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def model_prob_yes(hist, target, close_epoch, now_epoch, momentum_weight=0.5):
    """Probability the last-minute average finishes >= target.

    hist: [(epoch, price), ...] oldest first, about 1 per second.
    momentum_weight: how much to trust the last minute's direction
                     (0 = ignore it, 1 = assume it continues at full speed).
    """
    pts = [(t, p) for t, p in hist if now_epoch - t <= 300]
    if len(pts) < 30 or not target:
        return None
    spot = pts[-1][1]
    tau = max(0.0, close_epoch - now_epoch)          # seconds left

    # volatility: how much the price jumps per second (in dollars)
    var_sum = dt_sum = 0.0
    for (t1, p1), (t2, p2) in zip(pts, pts[1:]):
        dt = t2 - t1
        if dt > 0 and p1 > 0:
            var_sum += math.log(p2 / p1) ** 2
            dt_sum += dt
    sigma = max(math.sqrt(var_sum / dt_sum) if dt_sum else 0, 2e-5) * spot

    # momentum: where it's been heading over the last 60 seconds ($/second)
    old = [p for t, p in pts if now_epoch - t >= 55]
    slope = (spot - old[-1]) / 60 * momentum_weight if old else 0.0

    # expected final-minute average and how uncertain it is
    if tau >= 60:
        mean = spot + slope * (tau - 30)
        var = sigma ** 2 * ((tau - 60) + 20)          # an average over 60s = 1/3 the variance
    else:
        start = close_epoch - 60
        seen = [p for t, p in pts if t >= start]       # part of the average already known
        elapsed = 60 - tau
        seen_mean = sum(seen) / len(seen) if seen else spot
        future_mean = spot + slope * tau / 2
        mean = (elapsed * seen_mean + tau * future_mean) / 60
        var = (tau / 60) ** 2 * sigma ** 2 * tau / 3
    if var <= 0:
        return 1.0 if mean >= target else 0.0
    return norm_cdf((mean - target) / math.sqrt(var))


# ----------------------------------------------------------------------------
# Strategy decisions
# ----------------------------------------------------------------------------

def swing(mids, now_epoch, lookback=60):
    """How far the YES price moved (high - low, cents) in the last `lookback` seconds."""
    vals = [m for t, m in mids if now_epoch - t <= lookback and m is not None]
    return (max(vals) - min(vals)) if len(vals) >= 2 else None


def side_prob(p_yes, side):
    if p_yes is None:
        return None
    return p_yes if side == "yes" else 1 - p_yes


def smart_stake(cfg, conf, swing_c):
    """Bet more when the trade looks safe, less when it looks risky."""
    swingy = swing_c is not None and swing_c > 15
    if conf >= 0.96 and not swingy:
        return 0.12
    if conf >= 0.92 and not swingy:
        return 0.10
    if conf >= 0.88:
        return 0.08
    return 0.075


def decide(cfg, q, info, pick_entry):
    """Returns (side or None, reason, stake_fraction).
    info = {"model_p": YES probability or None, "swing": cents or None}"""
    mode = cfg.get("mode", "favorite")
    p_yes, sw = info.get("model_p"), info.get("swing")
    stake = cfg["stake_fraction"]

    if mode == "underdog":
        if sw is None or sw < cfg["underdog_min_swing_cents"]:
            return None, f"not swingy enough (swing {sw}c)", stake
        lo, hi = cfg["underdog_min_cents"], cfg["underdog_max_cents"]
        cheap = [(q[f"{s}_ask"], s) for s in ("yes", "no")
                 if q.get(f"{s}_ask") is not None and lo <= q[f"{s}_ask"] <= hi]
        if not cheap:
            return None, f"no side priced {lo}-{hi}c", stake
        ask, side = min(cheap)
        return side, f"underdog {side} @ {ask}c, swing {sw:.0f}c", stake

    if mode == "predict":
        if p_yes is None:
            return None, "no coin-price model yet", stake
        best = None
        for side in ("yes", "no"):
            ask, sp = q.get(f"{side}_ask"), side_prob(p_yes, side)
            if ask is None or not (cfg["predict_min_price_cents"] <= ask <= cfg["max_entry_price_cents"]):
                continue
            edge = sp * 100 - ask
            if sp >= cfg["predict_min_prob"] and edge >= cfg["predict_min_edge_cents"]:
                if not best or edge > best[0]:
                    best = (edge, side, ask, sp)
        if not best:
            return None, f"model {p_yes:.2f} yes: no side with enough edge", stake
        edge, side, ask, sp = best
        return side, f"model says {side} {sp:.0%} vs price {ask}c (edge {edge:.0f}c)", stake

    # "favorite" (the original strategy), optionally filtered / sized by the model
    side, reason = pick_entry(q, cfg)
    if not side:
        return None, reason, stake
    sp = side_prob(p_yes, side)
    need = cfg.get("model_min_prob")
    if need:
        if sp is None:
            return None, "no coin-price model yet", stake
        if sp < need:
            return None, f"{reason}, but model only {sp:.0%} (< {need:.0%})", stake
        reason += f"; model {sp:.0%}"
    if cfg.get("sizing") == "smart":
        conf = sp if sp is not None else q[f"{side}_ask"] / 100
        stake = smart_stake(cfg, conf, sw)
        reason += f"; confidence {conf:.0%} -> stake {stake:.1%}"
    return side, reason, stake
