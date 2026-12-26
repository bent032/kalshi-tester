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


class CoinbaseStream:
    """Live price stream from Coinbase's public websocket (no login): every trade
    arrives within milliseconds, instead of asking for the price once a second.
    Runs in the background and reconnects by itself. Needs `pip install websocket-client`;
    without it (or if the stream drops) the bot falls back to asking once a second."""
    URL = "wss://ws-feed.exchange.coinbase.com"
    JUMP = 0.0002      # 0.02% since the last check (about $20 on a $100k Bitcoin)

    def __init__(self, coins, start=True):
        self.coins = sorted(set(coins))
        self.prices = {}            # coin -> (received_at, price)
        self.connected = False
        self.messages = 0
        self.connects = 0
        import threading
        self.jumped = threading.Event()   # set when a coin moves sharply since the last check
        self.marks = {}                   # coin -> price at the last check
        if start:
            threading.Thread(target=self._run, daemon=True).start()

    def handle(self, raw):
        d = json.loads(raw)
        if d.get("type") == "ticker" and d.get("price"):
            coin, price = d["product_id"].split("-")[0], float(d["price"])
            self.prices[coin] = (time.time(), price)
            self.messages += 1
            ref = self.marks.get(coin)
            if ref and abs(price / ref - 1) >= self.JUMP:
                self.jumped.set()

    def mark(self):
        """Call at the start of every check: jumps are measured from here."""
        self.jumped.clear()
        self.marks = {c: p for c, (_, p) in list(self.prices.items())}

    def wait_for_jump(self, secs):
        """Sleep up to `secs`, but return True immediately if a coin jumps."""
        return self.jumped.wait(secs)

    def _run(self):
        try:
            import websocket   # websocket-client
        except ImportError:
            print("price stream: websocket-client not installed, using once-a-second prices", flush=True)
            return
        backoff = 1
        while True:
            try:
                ws = websocket.create_connection(self.URL, timeout=15)
                ws.send(json.dumps({"type": "subscribe", "channels": ["ticker"],
                                    "product_ids": [f"{c}-USD" for c in self.coins]}))
                self.connected, backoff = True, 1
                self.connects += 1
                while True:
                    self.handle(ws.recv())
            except Exception as e:
                self.connected = False
                print(f"price stream dropped ({e.__class__.__name__}), reconnecting in {backoff}s", flush=True)
                time.sleep(backoff)
                backoff = min(30, backoff * 2)

    def latest(self, coin, max_age=10):
        hit = self.prices.get(coin)
        if self.connected and hit and time.time() - hit[0] <= max_age:
            return hit[1]
        return None


class SpotFeed:
    """Latest price per coin + the last 15 minutes of history.
    Uses the live stream when it's up, otherwise asks Coinbase/Kraken (max once a second).
    Never raises: if everything fails, the price is None and the model-based
    strategies simply don't trade that moment."""
    def __init__(self, sources=(coinbase_price, kraken_price), ttl=0.9, stream=None):
        self.sources, self.ttl, self.stream = list(sources), ttl, stream
        self.hist = {}       # coin -> deque[(epoch, price)]
        self.last = {}       # coin -> (fetched_at, price)
        self.errors = 0

    # The model's idea of "a typical move" depends on how far apart its samples are, so history
    # stays at 2 points a second however fast the bot checks. The newest price is always included.
    HIST_GAP = 0.5

    def _add(self, coin, t, p):
        h = self.hist.setdefault(coin, deque(maxlen=2400))
        if len(h) >= 2 and h[-1][0] - h[-2][0] < self.HIST_GAP - 0.02:
            h[-1] = (t, p)
        else:
            h.append((t, p))

    def get(self, coin, now_epoch):
        if self.stream:
            p = self.stream.latest(coin)
            if p is not None:
                self._add(coin, now_epoch, p)
                return p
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
        self._add(coin, now_epoch, price)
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


def vol_per_sec(pts):
    """Typical size of a 1-second move, as a fraction of the price."""
    var_sum = dt_sum = 0.0
    for (t1, p1), (t2, p2) in zip(pts, pts[1:]):
        dt = t2 - t1
        if dt > 0 and p1 > 0:
            var_sum += math.log(p2 / p1) ** 2
            dt_sum += dt
    return max(math.sqrt(var_sum / dt_sum) if dt_sum else 0, 2e-5)


def jump_z(hist, now_epoch, secs=5):
    """How unusual the last `secs` seconds' move was, in 'typical moves'.
    +4 = a sharp jump up, -4 = a sharp drop, around 0 = normal."""
    pts = [(t, p) for t, p in hist if now_epoch - t <= 300]
    if len(pts) < 30:
        return None
    then = [(t, p) for t, p in pts if t <= now_epoch - secs]
    if not then:
        return None
    t0, p0 = then[-1]
    t1, p1 = pts[-1]
    dt = max(1.0, t1 - t0)
    return math.log(p1 / p0) / (vol_per_sec(pts[:-secs] or pts) * math.sqrt(dt))


def in_skip_window(close_dt, windows):
    """True if this market closes inside one of the [["08:20","08:50"], ...] New York
    time windows on a weekday (news/stock-market-open times)."""
    if not windows or close_dt is None:
        return False
    from zoneinfo import ZoneInfo
    et = close_dt.astimezone(ZoneInfo("America/New_York"))
    if et.weekday() >= 5:
        return False
    hhmm = et.strftime("%H:%M")
    return any(a <= hhmm <= b for a, b in windows)


def model_prob_yes(hist, target, close_epoch, now_epoch, momentum_weight=0.0, clamp=0.0):
    """Probability the last-minute average finishes >= target.

    hist: [(epoch, price), ...] oldest first, about 1 per second.
    momentum_weight: how much to trust the last minute's direction
                     (0 = ignore it, 1 = assume it continues at full speed).
                     Tested on real results: momentum made the model WORSE, so it's 0.
    clamp: never say less than this or more than 1 - this (0.02 = 2%..98%), because
           a model that says 0% and is wrong loses the whole bet.
    """
    pts = [(t, p) for t, p in hist if now_epoch - t <= 300]
    if len(pts) < 30 or not target:
        return None
    spot = pts[-1][1]
    tau = max(0.0, close_epoch - now_epoch)          # seconds left

    # volatility: how much the price jumps per second (in dollars)
    sigma = vol_per_sec(pts) * spot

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
        p = 1.0 if mean >= target else 0.0
    else:
        p = norm_cdf((mean - target) / math.sqrt(var))
    return min(1 - clamp, max(clamp, p))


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

    if mode in ("lag", "follow_btc"):
        # Catch Kalshi's delay: the real coin price just jumped, Kalshi hasn't caught up yet.
        if mode == "lag":
            z = info.get("jump_z")
            if z is None or abs(z) < cfg["lag_min_z"]:
                return None, f"no sharp coin move (z {z if z is None else round(z, 1)})", stake
            side = "yes" if z > 0 else "no"
            sp = side_prob(p_yes, side)
            if sp is None:
                return None, "no coin-price model yet", stake
            ask = q.get(f"{side}_ask")
            if ask is None or not (cfg["lag_min_price_cents"] <= ask <= cfg["lag_max_price_cents"]):
                return None, f"{side} price {ask}c out of range", stake
            gap = sp * 100 - ask
            if gap < cfg["lag_min_gap_cents"]:
                return None, f"Kalshi already caught up ({side} {ask}c vs model {sp:.0%})", stake
            return side, f"coin jumped (z {z:+.1f}): model {side} {sp:.0%} vs Kalshi {ask}c", stake
        # follow_btc: Bitcoin just jumped, this coin (and its Kalshi price) hasn't moved yet
        bz, oz, mv = info.get("btc_jump_z"), info.get("jump_z"), info.get("mid_move5")
        if info.get("is_btc"):
            return None, "follow_btc only trades ETH/SOL", stake
        if bz is None or abs(bz) < cfg["follow_min_btc_z"]:
            return None, f"no sharp BTC move (z {bz if bz is None else round(bz, 1)})", stake
        if oz is not None and abs(oz) >= cfg["follow_max_own_z"]:
            return None, "this coin already moved", stake
        side = "yes" if bz > 0 else "no"
        if mv is not None and (mv if side == "yes" else -mv) >= 3:
            return None, "Kalshi price already moved", stake
        ask = q.get(f"{side}_ask")
        if ask is None or not (cfg["lag_min_price_cents"] <= ask <= cfg["lag_max_price_cents"]):
            return None, f"{side} price {ask}c out of range", stake
        return side, f"BTC jumped (z {bz:+.1f}), this coin hasn't yet: buy {side} @ {ask}c", stake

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

    if mode == "streak":
        # The coin finished the same way `streak_length` markets in a row: bet that it ends.
        prev = (info.get("prev_results") or [])[:cfg["streak_length"]]
        if len(prev) < cfg["streak_length"] or None in prev or len(set(prev)) > 1:
            return None, f"no streak (last results: {', '.join(str(p) for p in prev) or 'unknown'})", stake
        side = "no" if prev[0] == "yes" else "yes"
        ask = q.get(f"{side}_ask")
        if ask is None or not (cfg["entry_threshold_cents"] <= ask <= cfg["max_entry_price_cents"]):
            return None, f"{side} price {ask}c out of range", stake
        return side, f"{len(prev)} {prev[0]} in a row: bet {side} @ {ask}c", stake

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


def line_distance(hist, target, close_epoch, now_epoch):
    """How far the coin is past the target, measured in typical moves for the time left.
    +2 = comfortably above the target, -2 = comfortably below."""
    pts = [(t, p) for t, p in hist if now_epoch - t <= 300]
    left = close_epoch - now_epoch
    if len(pts) < 30 or not target or left <= 0:
        return None
    return math.log(pts[-1][1] / target) / (vol_per_sec(pts) * math.sqrt(left))


def warning_points(ad, q, info, close_dt):
    """How risky the market looks right now (0-3), for the adaptive strategy."""
    swing = info.get("swing") or 0
    pts = sum(swing > x for x in ad["swing_cents"])
    pts += in_skip_window(close_dt, ad["news_times_et"])
    pts += abs(info.get("jump_z") or 0) > ad["jump_z"]
    bid, ask = q.get("yes_bid"), q.get("yes_ask")
    pts += not (bid and ask) or ask - bid > ad["spread_cents"]
    return min(3, pts)


def adapt(cfg, q, info, close_dt):
    """Adaptive strategy: the entry price, wait time and stop distance for this moment's
    warning points. Every other strategy gets its own settings back unchanged."""
    ad = cfg.get("adaptive")
    if not ad:
        return cfg
    pts = warning_points(ad, q, info, close_dt)
    return dict(cfg, warning_points=pts,
                entry_threshold_cents=min(92, cfg["entry_threshold_cents"] + ad["entry_step_cents"] * pts),
                hold_seconds=cfg["hold_seconds"] + ad["hold_step_seconds"] * pts,
                stop_gap_cents=ad["stop_gap_cents"] + ad["stop_step_cents"] * pts)


def stop_price(cfg, ask):
    """The stop for a trade bought at `ask`: fixed for most strategies, set per trade for adaptive."""
    if cfg.get("stop_gap_cents"):
        return max(5, min(80, ask - cfg["stop_gap_cents"]))
    return cfg.get("stop_loss_cents")


def extra_filter(cfg, held, ticker, side, q, info, now_epoch, pick_entry):
    """Extra conditions on top of decide(), shared by the live bot and the backtest.
    Call it on every check (even when side is None) so it can time how long a price has held.
    held: {ticker: [side, since, last seen]}. Returns None if fine, else why not to buy."""
    if cfg.get("hold_seconds"):
        raw = pick_entry(q, cfg)[0]
        h = held.get(ticker)
        if not raw:
            held.pop(ticker, None)
        elif not h or h[0] != raw or now_epoch - h[2] > 3:   # new side, or we lost sight of it
            h = held[ticker] = [raw, now_epoch, now_epoch]
        else:
            h[2] = now_epoch
        if side and (raw != side or now_epoch - h[1] < cfg["hold_seconds"]):
            return f"waiting for the price to hold {cfg['hold_seconds']}s"
    if not side:
        return None
    if cfg.get("adaptive") and cfg["warning_points"] >= cfg["adaptive"]["skip_at_points"]:
        return f"too risky ({cfg['warning_points']} warning points)"
    calm = cfg.get("calm_max_swing_cents")
    if calm is not None and (info.get("swing") or 0) > calm:
        return f"too swingy ({info['swing']:.0f}c in the last minute)"
    need = cfg.get("min_line_distance")
    if need:
        z = info.get("line_z")
        z = None if z is None else (z if side == "yes" else -z)
        if z is None or z < need:
            return f"coin not far enough past the target ({z if z is None else round(z, 1)} < {need})"
    return None


# ----------------------------------------------------------------------------
# Exits (everything except settlement)
# ----------------------------------------------------------------------------

def exit_signal(cfg, pos, q, info, held_secs):
    """Returns (how, reason) if the position should be sold now, else None."""
    side, entry = pos["side"], pos["entry_cents"]
    bid = q.get(f"{side}_bid")
    if bid is None:
        return None
    tp_mult, tp_cents = cfg.get("take_profit_multiple"), cfg.get("take_profit_cents")
    targets = ([entry * tp_mult] if tp_mult else []) + ([tp_cents] if tp_cents else [])
    if targets and bid >= min(99, min(targets)):
        return "take_profit", f"bid {bid}c hit take-profit {min(99, min(targets)):g}c"
    st, sl, mh = cfg.get("scalp_target_cents"), cfg.get("scalp_stop_cents"), cfg.get("scalp_max_hold_seconds")
    if st and bid >= entry + st:
        return "scalp_profit", f"bid {bid}c >= entry {entry:g}c + {st}c"
    if sl and bid <= entry - sl:
        return "scalp_stop", f"bid {bid}c <= entry {entry:g}c - {sl}c"
    if mh and held_secs >= mh:
        return "scalp_timeout", f"held {held_secs:.0f}s, selling at {bid}c"
    ms = cfg.get("model_stop_prob")
    sp = side_prob(info.get("model_p"), side)
    if ms and sp is not None and sp < ms:
        return "model_stop", f"model dropped to {sp:.0%} (< {ms:.0%}), bid still {bid}c"
    stop = pos.get("stop_cents") or cfg.get("stop_loss_cents")
    if stop and bid < stop:
        return "stop_loss", f"bid {bid}c < {stop:g}c"
    return None
