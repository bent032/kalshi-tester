"""
Kalshi hourly and daily Bitcoin bot -- PAPER MONEY ONLY.

Bets on "Bitcoin above $X at this time" (series KXBTCD). The 5pm New York market is the daily one,
every other hour is an hourly one. Each strat has its own $1,000 pretend balance, makes at most one
bet per market time, and holds it until Kalshi settles. Strats are settings in config.json:
  buy   pay the asking price for a side (Yes or No) once it is in the price range
  post  offer to buy at the best bid and wait. Counted as bought only when someone then trades at a
        worse price than ours, which means our offer must have been taken.
  both  buy the busiest Yes and the busiest No in the price range together, the same number of each, so
        the pair wins as long as Bitcoin ends between the two prices.
Extra conditions a strat can have:
  btc              "hot": Bitcoin moved more in the last 15 minutes than it usually did over the last 4 hours.
                   "calm": it moved less in the last hour than over the last 4 hours.
  min_distance_pct Bitcoin is already at least this far past the market's price, on our side.
  dropped_cents    our side costs at least this much less than an hour ago.
  steady_above     our side's bid never went below this in the last two hours (looked at every 5 minutes).
The bot only READS public data. It has no Kalshi account, API key or order code.

Run:  python bot.py --minutes 330 [--data-dir DIR] [--git-save]
      python bot.py --once      (one pass)
      python bot.py --report    (balances)
"""
import argparse
import csv
import json
import math
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
KALSHI = ("https://api.elections.kalshi.com/trade-api/v2",
          "https://external-api.kalshi.com/trade-api/v2")
NEW_YORK = ZoneInfo("America/New_York")
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
DAILY_HOUR = 17
FEED = {"last": "not read yet"}     # where the last Bitcoin prices came from, shown with the balances


def utcnow():
    return datetime.now(timezone.utc)


def say(msg):
    print(f"[{utcnow():%Y-%m-%d %H:%M:%S}Z] {msg}", flush=True)


def kalshi(path, **params):
    query = "?" + urllib.parse.urlencode(params) if params else ""
    error = None
    for attempt in range(6):
        url = KALSHI[attempt % 2] + path + query
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "btc-paper-bot/1.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())
        except (OSError, ValueError) as e:
            error = e
            if getattr(e, "code", None) == 404:
                break
            time.sleep(1 + attempt)
    raise ConnectionError(f"{path}: {error}")


def btc_minutes():
    """Bitcoin's price at the end of each of the last few hundred minutes, oldest first."""
    start = int(time.time()) // 60 * 60    # the minute still running is left out
    for name, url, rows, close in (
            ("Coinbase", "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60", lambda d: d, 4),
            ("Kraken", "https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=1",
             lambda d: next(v for k, v in d["result"].items() if k != "last"), 4)):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "btc-paper-bot/1.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                got = sorted((int(c[0]), float(c[close])) for c in rows(json.loads(r.read())))
            prices = [p for t, p in got if t < start]
            FEED["last"] = f"{name}, {len(prices)} minutes, latest ${prices[-1]:,.2f}, read {utcnow():%Y-%m-%d %H:%M} UTC"
            return prices
        except (OSError, ValueError, KeyError, StopIteration, IndexError, TypeError) as e:
            say(f"No Bitcoin prices from {name}: {e}")
    raise ConnectionError("no Bitcoin prices")


# ---------------------------------------------------------------- pure rules

def cents(dollars):
    return round(float(dollars) * 100, 2) if dollars not in (None, "") else None


def event_ticker(close):
    t = close.astimezone(NEW_YORK)
    return f"KXBTCD-{t:%y}{MONTHS[t.month - 1]}{t:%d%H}"


def next_closes(now):
    """{'hourly': next hourly close, 'daily': next 5pm New York close}. The 5pm hour has no hourly market."""
    hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    ny = now.astimezone(NEW_YORK)
    day = ny.replace(hour=DAILY_HOUR, minute=0, second=0, microsecond=0)
    if day <= ny:
        day += timedelta(days=1)
    out = {"daily": day.astimezone(timezone.utc)}
    if hour != out["daily"]:
        out["hourly"] = hour
    return out


def fee(contracts, price, rate):
    p = price / 100
    return math.ceil(rate * contracts * p * (1 - p) * 100 - 1e-9) / 100


def quotes(m):
    """[(side, bid, ask)] in cents for both sides, or [] when the market has no real two-way price."""
    bid, ask = cents(m.get("yes_bid_dollars")), cents(m.get("yes_ask_dollars"))
    if not bid or not ask or ask >= 100:
        return []
    return [("yes", bid, ask), ("no", round(100 - ask, 2), round(100 - bid, 2))]


def offers(book, side):
    """[(ask in cents, contracts)], cheapest first. A bid for No at 30c is an offer of Yes at 70c."""
    bids = "no_dollars" if side == "yes" else "yes_dollars"
    return sorted((round(100 - float(p) * 100, 2), float(n))
                  for p, n in (book.get("orderbook_fp") or {}).get(bids) or [])


def fill(offered, budget, limit):
    """Buy the offers at or below `limit` cents until the budget runs out.
    Returns (contracts, average price in cents)."""
    n, spent = 0, 0.0
    for ask, size in offered:
        if ask > limit:
            break
        take = min(int(size), int((budget - spent) / (ask / 100) + 1e-9))
        n, spent = n + take, spent + take * ask / 100
    return n, round(spent / n * 100, 4) if n else None


def take(offered, n, limit):
    """Buy up to n contracts at or below `limit` cents. Returns (contracts, average price in cents)."""
    got, spent = 0, 0.0
    for ask, size in offered:
        if ask > limit:
            break
        k = min(int(size), n - got)
        got, spent = got + k, spent + k * ask
    return got, round(spent / got, 4) if got else None


def candidates(s, markets, left, recent):
    """Sides that fit strat settings `s` with `left` minutes to go, busiest market in the last minute first.
    `recent` = {ticker: contracts traded in the last minute}. Returns [(market, side, price)]."""
    if not s["last_minute"] <= left <= s["first_minute"]:
        return []
    out = []
    for m in markets:
        for side, bid, ask in quotes(m):
            price = bid if s["how"] == "post" else ask
            if s["min_price"] <= price <= s["max_price"] and ask - bid <= s["max_gap"]:
                out.append((m, side, price))
    return sorted(out, key=lambda c: -recent.get(c[0]["ticker"], 0))


def btc_mood(prices, mood):
    """Is Bitcoin "hot" or "calm" right now, compared with its usual minute-to-minute moves over 4 hours?"""
    moves = [math.log(b / a) ** 2 for a, b in zip(prices, prices[1:])][-240:]
    if len(moves) < 240:
        return False
    usual = sum(moves) / 240
    return sum(moves[-15:]) / 15 > usual if mood == "hot" else sum(moves[-60:]) / 60 < usual


def past_line(m, side, btc):
    """How far Bitcoin is past the market's price, in percent, counted from our side."""
    gap = (btc / float(m["floor_strike"]) - 1) * 100
    return gap if side == "yes" else -gap


def side_history(candles, side):
    """{minute: (bid, ask)} for one side, from Kalshi's one-minute candles."""
    out = {}
    for c in candles:
        bid, ask = cents(c["yes_bid"].get("close_dollars")), cents(c["yes_ask"].get("close_dollars"))
        if bid is not None and ask is not None:
            out[c["end_period_ts"]] = (bid, ask) if side == "yes" else (100 - ask, 100 - bid)
    return out


def dropped(history, minute, middle, cents_needed):
    old = history.get(minute - 3600)
    return bool(old) and sum(old) / 2 - middle >= cents_needed


def steady(history, minute, floor):
    seen = [history.get(minute - 300 * k) for k in range(1, 25)]
    return all(seen) and min(bid for bid, _ in seen) >= floor


def traded_through(trades, side, price):
    """Did anyone trade this side at a worse price than our offer? Then our offer was filled first."""
    for t in trades:
        yes = cents(t["yes_price_dollars"])
        if (yes if side == "yes" else 100 - yes) < price - 1e-6:
            return True
    return False


# ---------------------------------------------------------------- pretend accounts

class Account:
    COLS = ["ticker", "range", "side", "contracts", "price", "cost", "fee", "bought_at", "minutes_left",
            "result", "btc_price", "settled_at", "pnl", "balance_after"]

    def __init__(self, folder, start):
        os.makedirs(folder, exist_ok=True)
        self.path = os.path.join(folder, "paper_state.json")
        self.csv = os.path.join(folder, "trades.csv")
        self.s = {"start": start, "cash": start, "open": [], "trades": []}
        if os.path.exists(self.path):
            with open(self.path) as f:
                self.s = json.load(f)

    def save(self):
        with open(self.path + ".tmp", "w") as f:
            json.dump(self.s, f, indent=1)
        os.replace(self.path + ".tmp", self.path)

    @property
    def balance(self):
        """Cash plus what the open bets cost."""
        return round(self.s["cash"] + sum(p["cost"] for p in self.s["open"]), 2)

    def bets(self):
        """Market times we bet on. Both halves of a pair count as one bet."""
        return len({p["ticker"].rsplit("-", 1)[0] for p in self.s["open"] + self.s["trades"]})

    def settled(self):
        """{market time: profit} for the bets that are fully settled."""
        still_open, out = {p["ticker"].rsplit("-", 1)[0] for p in self.s["open"]}, {}
        for t in self.s["trades"]:
            event = t["ticker"].rsplit("-", 1)[0]
            if event not in still_open:
                out[event] = out.get(event, 0) + t["pnl"]
        return out

    def has_event(self, event):
        return any(p["ticker"].rsplit("-", 1)[0] == event for p in self.s["open"] + self.s["trades"])

    def buy(self, m, side, n, price, fee_paid, left, now):
        cost = round(n * price / 100, 2)
        if n < 1 or cost + fee_paid > self.s["cash"]:
            return None
        self.s["cash"] = round(self.s["cash"] - cost - fee_paid, 2)
        pos = {"ticker": m["ticker"], "range": m.get("yes_sub_title", ""), "side": side, "contracts": n,
               "price": price, "cost": cost, "fee": fee_paid,
               "bought_at": now.isoformat(timespec="seconds"), "minutes_left": left}
        self.s["open"].append(pos)
        self.save()
        return pos

    def settle(self, pos, result, btc_price, now):
        paid = pos["contracts"] * (result == pos["side"])
        self.s["cash"] = round(self.s["cash"] + paid, 2)
        self.s["open"].remove(pos)
        t = dict(pos, result=result, btc_price=btc_price, settled_at=now.isoformat(timespec="seconds"),
                 pnl=round(paid - pos["cost"] - pos["fee"], 2))
        t["balance_after"] = self.balance
        self.s["trades"].append(t)
        self.save()
        new = not os.path.exists(self.csv)
        with open(self.csv, "a", newline="") as f:
            w = csv.DictWriter(f, self.COLS)
            if new:
                w.writeheader()
            w.writerow(t)
        return t


# ---------------------------------------------------------------- the bot

class Bot:
    def __init__(self, cfg, data_dir, get=kalshi, btc=btc_minutes):
        self.cfg, self.get, self.btc = cfg, get, btc
        self.acct = {n: Account(os.path.join(data_dir, cfg["round"], n), cfg["starting_paper_balance"])
                     for n in cfg["run"]}
        self.volume = {}    # ticker -> (minute, contracts traded so far)
        self.posted = {}    # strat -> (time posted, [(market, side, price)])

    def step(self, now=None):
        now = now or utcnow()
        self.settle(now)
        if self.test_over(now):
            return
        for kind, close in next_closes(now).items():
            left = int((close - now).total_seconds() / 60 + 0.5)
            event = event_ticker(close)
            active = [n for n in self.acct if self.wants(n, kind, event, left)]
            if not active:
                continue
            try:
                markets = [m for m in self.get("/markets", event_ticker=event, limit=1000)["markets"]
                           if m.get("status") == "active"]
            except ConnectionError as e:
                say(f"No {kind} prices this minute: {e}")
                continue
            recent = self.traded_last_minute(markets, now)
            for n in active:
                try:
                    self.trade(n, markets, left, recent, now)
                except ConnectionError as e:
                    say(f"[{n}] skipped this minute: {e}")

    def wants(self, name, kind, event, left):
        """Is this strat still looking for a bet here? One minute early so that recent volume is known."""
        s, a = self.cfg["strategies"][name], self.acct[name]
        return (s["market"] == kind and s["last_minute"] - 1 <= left <= s["first_minute"] + 1
                and not a.has_event(event)
                and (self.cfg["stop_after_trades"] is None or a.bets() < self.cfg["stop_after_trades"]))

    def test_over(self, now):
        """Past the test's last day? Open bets are still settled after that."""
        return bool(self.cfg.get("last_bet_before")) and now >= datetime.fromisoformat(self.cfg["last_bet_before"])

    def finished(self, now=None):
        return self.test_over(now or utcnow()) and not any(a.s["open"] for a in self.acct.values())

    def traded_last_minute(self, markets, now):
        stamp, out = now.timestamp(), {}
        for m in markets:
            total = float(m.get("volume_fp") or 0)
            before = self.volume.get(m["ticker"])
            if before and stamp - before[0] < 150:
                out[m["ticker"]] = total - before[1]
            self.volume[m["ticker"]] = (stamp, total)
        self.volume = {t: v for t, v in self.volume.items() if stamp - v[0] < 3600}
        return out

    def trade(self, name, markets, left, recent, now):
        s, a = self.cfg["strategies"][name], self.acct[name]
        stake = a.s["cash"] * s.get("stake_fraction", self.cfg["stake_fraction"])
        if s["how"] == "post":
            if not self.collect(name, stake, left, recent, now):
                self.posted[name] = (now, candidates(s, markets, left, recent))
            return
        found = candidates(s, markets, left, recent)
        if found:
            found = self.passes(s, found, now)
        if s["how"] == "both":
            self.buy_pair(name, found, stake, left, now)
            return
        for m, side, ask in found:
            limit = ask + self.cfg["max_slip_cents"]
            n, avg = fill(offers(self.get(f"/markets/{m['ticker']}/orderbook"), side), stake, limit)
            if n and n * avg / 100 >= stake * self.cfg["min_fill_fraction"]:
                if self.record(name, m, side, n, avg, fee(n, avg, self.cfg["taker_fee_rate"]), left, now):
                    return

    def passes(self, s, found, now):
        """Keep the candidates that meet the strat's extra conditions."""
        if "btc" in s or "min_distance_pct" in s:
            prices = self.btc()
            if "btc" in s and not btc_mood(prices, s["btc"]):
                return []
            if "min_distance_pct" in s:
                found = [c for c in found if past_line(c[0], c[1], prices[-1]) >= s["min_distance_pct"]]
        if found and ("dropped_cents" in s or "steady_above" in s):
            minute = int(now.timestamp() + 30) // 60 * 60
            got = self.get("/markets/candlesticks", market_tickers=",".join({c[0]["ticker"] for c in found}),
                           start_ts=minute - 7500, end_ts=minute, period_interval=1)["markets"]
            candles = {m["market_ticker"]: m["candlesticks"] for m in got}
            keep = []
            for m, side, ask in found:
                h = side_history(candles.get(m["ticker"], []), side)
                bid = next(b for q, b, _ in quotes(m) if q == side)
                if "dropped_cents" in s and not dropped(h, minute, (bid + ask) / 2, s["dropped_cents"]):
                    continue
                if "steady_above" in s and not (bid >= s["steady_above"] and steady(h, minute, s["steady_above"])):
                    continue
                keep.append((m, side, ask))
            found = keep
        return found

    def buy_pair(self, name, found, stake, left, now):
        legs = [next((c for c in found if c[1] == side), None) for side in ("yes", "no")]
        if not all(legs):
            return
        want = int(stake / (sum(c[2] for c in legs) / 100))
        books = [offers(self.get(f"/markets/{m['ticker']}/orderbook"), side) for m, side, _ in legs]
        limits = [ask + self.cfg["max_slip_cents"] for _, _, ask in legs]
        n = min(take(b, want, top)[0] for b, top in zip(books, limits))
        if n < 1 or n < want * self.cfg["min_fill_fraction"]:
            return
        for (m, side, _), book, top in zip(legs, books, limits):
            avg = take(book, n, top)[1]
            self.record(name, m, side, n, avg, fee(n, avg, self.cfg["taker_fee_rate"]), left, now)

    def collect(self, name, stake, left, recent, now):
        """Was one of the offers we posted last minute taken? The first one taken is the bet."""
        since, posted = self.posted.pop(name, (now, []))
        if (now - since).total_seconds() > 150:
            return False    # the bot was away: those offers no longer stand for real ones
        for m, side, price in sorted(posted, key=lambda c: -recent.get(c[0]["ticker"], 0)):
            if recent.get(m["ticker"]) == 0:
                continue
            got = self.get("/markets/trades", ticker=m["ticker"], limit=1000,
                           min_ts=math.ceil(since.timestamp()), max_ts=int(now.timestamp()))["trades"]
            if traded_through(got, side, price):
                return self.record(name, m, side, int(stake / (price / 100)), price, 0, left, now)
        return False

    def record(self, name, m, side, n, price, fee_paid, left, now):
        pos = self.acct[name].buy(m, side, n, price, fee_paid, left, now)
        if pos:
            say(f"[{name}] BOUGHT {side.upper()} {pos['range']} x{n} at {price:g}c "
                f"(${pos['cost']:.2f}), {left} minutes left")
        return bool(pos)

    def settle(self, now):
        results = {}
        for name, a in self.acct.items():
            for pos in list(a.s["open"]):
                tk = pos["ticker"]
                close = datetime.fromisoformat(pos["bought_at"]) + timedelta(minutes=pos["minutes_left"])
                if now < close:
                    continue
                if tk not in results:
                    try:
                        results[tk] = self.get(f"/markets/{tk}")["market"]
                    except ConnectionError as e:
                        say(f"No result yet for {tk}: {e}")
                        results[tk] = {}
                m = results[tk]
                if m.get("result") in ("yes", "no"):
                    t = a.settle(pos, m["result"], m.get("expiration_value"), now)
                    say(f"[{name}] {'WON' if t['pnl'] > 0 else 'LOST'} {t['pnl']:+.2f} on {pos['side'].upper()} "
                        f"{pos['range']}, balance ${a.balance:,.2f}")

    def run(self, minutes, save):
        """One pass at the top of every minute, the same rhythm as the backtest."""
        end, saved, last = time.time() + minutes * 60, 0, None
        try:
            self.btc()      # only to show in the results that the price feed works
        except ConnectionError as e:
            FEED["last"] = str(e)
        while True:
            self.step()
            state = [(a.bets(), a.s["cash"]) for a in self.acct.values()]
            over = time.time() + 60 > end or self.finished()
            if state != last or over or time.time() - saved > 1800:
                save()
                saved, last = time.time(), state
            if over:
                return
            time.sleep(60 - time.time() % 60)

    def report(self):
        lines = ["| Strat | Balance | Total profit | Settled | Won | Open bets |", "|---|---|---|---|---|---|"]
        for n, a in sorted(self.acct.items(), key=lambda x: -x[1].balance):
            t = a.settled()
            lines.append(f"| {n} | ${a.balance:,.2f} | ${a.balance - a.s['start']:+,.2f} | {len(t)} | "
                         f"{sum(x > 0 for x in t.values())} | {len(a.s['open'])} |")
        return "\n".join(lines)


def git_save(folder, bot):
    """Commit and push the results folder (its own checkout of the btc-results branch)."""
    def git(*a):
        return subprocess.run(["git", "-C", folder, *a], capture_output=True, text=True)
    with open(os.path.join(folder, "README.md"), "w") as f:
        f.write(f"# BTC hourly and daily paper bot\n\nUpdated {utcnow():%Y-%m-%d %H:%M} UTC\n\n{bot.report()}\n\n"
                f"Bitcoin prices: {FEED['last']}\n")
    git("add", "-A")
    if git("diff", "--cached", "--quiet").returncode:
        git("commit", "-m", f"btc bot results {utcnow():%Y-%m-%dT%H:%MZ}")
    r = git("push")
    if r.returncode:
        say(f"Saving to GitHub failed, will retry later: {r.stderr.strip()[-200:]}")


def main():
    ap = argparse.ArgumentParser(description="Kalshi hourly and daily BTC paper bot")
    ap.add_argument("--minutes", type=float, default=330)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--finished", action="store_true", help="print yes once the test is over, else no")
    ap.add_argument("--git-save", action="store_true")
    ap.add_argument("--data-dir", default=os.path.join(HERE, "data"))
    a = ap.parse_args()
    with open(os.path.join(HERE, "config.json")) as f:
        bot = Bot(json.load(f), a.data_dir)
    if a.finished:
        print("yes" if bot.finished() else "no")
        return
    if not a.report:
        bot.run(0 if a.once else a.minutes, (lambda: git_save(a.data_dir, bot)) if a.git_save else (lambda: None))
    print(bot.report())


if __name__ == "__main__":
    main()
