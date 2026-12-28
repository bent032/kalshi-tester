"""
Kalshi daily-high-temperature bot -- PAPER MONEY ONLY.

Each strat has its own $1,000 pretend balance. `run` in config.json lists the ones that trade.
  forecast  Turn the National Weather Service's blended forecast (NBM) into a chance for each
            temperature range, and buy a range when Kalshi's price is well below that chance.
  late_day  In the late afternoon, take the day's high so far from the official climate report
            Kalshi settles on. If it isn't expected to get that warm again, buy that range.
  patient_no_low  Post offers to buy "No" on daily-low ranges and wait (class PatientLow below).
  both_sides_low, wide_gap_no, calm_no, extra_safe_no, top_price_no  Built on patient_no_low.
  The other 10 are in strats.py.

They buy from the offers actually on Kalshi's order book and hold to settlement.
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
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from strats import PATIENT, STRATS, View

HERE = os.path.dirname(os.path.abspath(__file__))
KALSHI = ("https://api.elections.kalshi.com/trade-api/v2",
          "https://external-api.kalshi.com/trade-api/v2")
NWS = "https://api.weather.gov"
NBM = "https://noaa-nbm-grib2-pds.s3.amazonaws.com"
NBM_CYCLES = (1, 7, 13, 19)   # the runs that carry the full probability forecast
PATIENT_LOW = ("patient_no_low", "both_sides_low", "wide_gap_no", "calm_no", "extra_safe_no", "top_price_no")
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def utcnow():
    return datetime.now(timezone.utc)


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def say(msg):
    print(f"[{utcnow():%Y-%m-%d %H:%M:%S}Z] {msg}", flush=True)


# ---------------------------------------------------------------- downloads

class Fetcher:
    def raw(self, url, timeout=20):
        req = urllib.request.Request(url, headers={"User-Agent": "weather-paper-bot/1.0",
                                                   "Accept": "application/json, */*"})
        for attempt in range(1, 6):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.read()
            except (OSError, urllib.error.URLError) as e:
                too_fast = getattr(e, "code", None) == 429    # asked to slow down: wait longer
                if getattr(e, "code", None) == 404 or attempt == 5 or (attempt == 2 and not too_fast):
                    raise ConnectionError(f"{url}: {e}") from e
                time.sleep(3 * attempt if too_fast else 2)

    def json(self, url):
        return json.loads(self.raw(url))

    def kalshi(self, path, **params):
        query = "?" + urllib.parse.urlencode(params) if params else ""
        for i, base in enumerate(KALSHI):
            try:
                return self.json(base + path + query)
            except ConnectionError:
                if i == len(KALSHI) - 1:
                    raise


# ---------------------------------------------------------------- pure rules

def dollars_to_cents(v):
    return round(float(v) * 100, 2) if v not in (None, "") else None


def event_date(ticker):
    """KXHIGHNY-26DEC26-B45.5 -> 2026-12-26"""
    m = re.search(r"-(\d\d)([A-Z]{3})(\d\d)(?:-|$)", ticker)
    return date(2000 + int(m[1]), MONTHS.index(m[2]) + 1, int(m[3])) if m else None


def wins(market, temp):
    """Would this market settle Yes if the official high were `temp` (whole degrees F)?"""
    kind, lo, hi = market["strike_type"], market.get("floor_strike"), market.get("cap_strike")
    return {"greater": lambda: temp > lo, "greater_or_equal": lambda: temp >= lo,
            "less": lambda: temp < hi, "less_or_equal": lambda: temp <= hi,
            "between": lambda: lo <= temp <= hi}[kind]()


def temp_chances(mean, sd, s):
    """Chance of each whole-degree high, from the forecast mean and spread."""
    mu, sg = mean + s["bias_f"], math.hypot(sd * s["sd_scale"], s["extra_sd_f"])
    cdf = lambda x: 0.5 * (1 + math.erf((x - mu) / sg / math.sqrt(2)))
    return {t: cdf(t + .5) - cdf(t - .5) for t in range(int(mu - 8 * sg), int(mu + 8 * sg) + 1)}


def chance(market, chances):
    return sum(p for t, p in chances.items() if wins(market, t))


def fee(contracts, cents, rate):
    p = cents / 100
    return math.ceil(rate * contracts * p * (1 - p) * 100 - 1e-9) / 100


def offers(book, side):
    """[(ask in cents, contracts)], cheapest first. A bid for No at 30c is an offer of Yes at 70c."""
    bids = "no_dollars" if side == "yes" else "yes_dollars"
    return sorted((round(100 - float(p) * 100, 2), float(n))
                  for p, n in (book.get("orderbook_fp") or {}).get(bids) or [])


def fill(offered, budget, limit):
    """Buy up the offers at or below `limit` cents until the budget runs out.
    Returns (contracts, average price in cents)."""
    n, spent = 0, 0.0
    for ask, size in offered:
        take = min(int(size), int((budget - spent) / (ask / 100) + 1e-9)) if ask <= limit else 0
        if ask > limit:
            break
        n, spent = n + take, spent + take * ask / 100
    return n, round(spent / n * 100, 4) if n else None


def highest_worthwhile(p, s, rate):
    """Most we'd pay, in cents, and still keep the strat's edge after the fee."""
    c = s["max_ask_cents"]
    while c > 0 and p * 100 - c - rate * c * (1 - c / 100) < s["min_edge_cents"]:
        c -= 1
    return c


def parse_nbp(text, stations):
    """NBM probability bulletin -> {station: {date: (mean, sd)}} for daily highs."""
    out = {}
    for st in stations:
        i = text.find(f" {st} ")
        if i < 0:
            continue
        lines = text[i:i + 3000].split("\n")
        run = re.search(r"(\d+)/(\d+)/(\d{4})\s+(\d\d)00 UTC", lines[0])
        rows = {ln[:7].strip(): [int(x) for x in re.findall(r"-?\d+", ln[7:])] for ln in lines[1:14]}
        issued = datetime(int(run[3]), int(run[1]), int(run[2]), int(run[4]), tzinfo=timezone.utc)
        days = {}
        for utc, hours, mean, sd in zip(rows["UTC"], rows["FHR"], rows["TXNMN"], rows["TXNSD"]):
            if utc == 0:   # 00 UTC columns are daytime highs; 12 UTC columns are overnight lows
                days[(issued + timedelta(hours=hours - 12)).date()] = (mean, sd)
        out[st] = days
    return out


def parse_nbs(text, stations):
    """NBM short-range bulletin -> {station: [(time, temperature)]}, every 3 hours."""
    out = {}
    for st in stations:
        i = text.find(f" {st} ")
        if i < 0:
            continue
        lines = text[i:i + 1500].split("\n")
        run = re.search(r"(\d+)/(\d+)/(\d{4})\s+(\d\d)00 UTC", lines[0])
        issued = datetime(int(run[3]), int(run[1]), int(run[2]), int(run[4]), tzinfo=timezone.utc)
        rows = {ln[:5].strip(): ln[5:].rstrip() for ln in lines[1:12]}
        cells = lambda k: [int(rows[k][j:j + 3]) for j in range(0, len(rows[k]), 3) if rows[k][j:j + 3].strip()]
        out[st] = [(issued + timedelta(hours=h), t) for h, t in zip(cells("FHR"), cells("TMP"))]
    return out


def rest_of_today(points, now, midnight):
    slack = timedelta(minutes=90)
    return [t for when, t in points or [] if now - slack < when <= midnight + timedelta(days=1) + slack]


def cold_evening(market, points, now, midnight, margin):
    """Could the rest of the day get within `margin` degrees of this low-temperature range?
    Yes when there is no forecast, so the bot stays out."""
    if market.get("cap_strike") is None:
        return False
    left = rest_of_today(points, now, midnight)
    top = market["cap_strike"] - (market["strike_type"] == "less")
    return not left or min(left) - margin <= top


def drops_out(market, points, now, midnight, margin):
    """Could the rest of the day fall below this low-temperature range, give or take `margin` degrees?
    Yes when there is no forecast, so the bot stays out."""
    if market.get("floor_strike") is None:
        return False
    left = rest_of_today(points, now, midnight)
    return not left or min(left) - margin < market["floor_strike"] + (market["strike_type"] == "greater")


def read_day(features, midnight, now):
    """Station readings -> top, low and latest temperature today, and hours since the top was seen.
    Uses the exact tenths in the hourly report, not the rounded 5-minute readings."""
    f = lambda sign, digits: round((-1 if sign == "1" else 1) * int(digits) / 10 * 9 / 5 + 32)
    temps, tops, lows = [], [], []
    for x in features:
        t, raw = parse_time(x["properties"]["timestamp"]), x["properties"].get("rawMessage") or ""
        exact = re.search(r" T([01])(\d{3})[01]\d{3}", raw)
        if t < midnight or t > now or not exact:
            continue
        temps.append((t, f(*exact.groups())))
        if t - timedelta(hours=6) >= midnight:   # six-hour max and min, if all of it is today
            tops += [f(*g) for g in re.findall(r"RMK.* 1([01])(\d{3})(?= |$)", raw)]
            lows += [f(*g) for g in re.findall(r"RMK.* 2([01])(\d{3})(?= |$)", raw)]
    if not temps or now - max(temps)[0] > timedelta(minutes=90):
        return {}
    hottest = max(v for _, v in temps)
    return {"top": max(tops + [hottest]), "low": min(lows + [v for _, v in temps]),
            "now_temp": max(temps)[1],
            "since_top": (now - max(t for t, v in temps if v == hottest)).total_seconds() / 3600}


def parse_cli(text):
    """NWS daily climate report -> (day it covers, high so far) or None."""
    d = re.search(r"CLIMATE SUMMARY FOR\s+([A-Z]{3})[A-Z]*\s+(\d+)\s+(\d{4})", text)
    t = re.search(r"^\s*TEMPERATURE \(F\).*?^\s*MAXIMUM\s+(-?\d+)", text, re.S | re.M)
    if not d or not t or d[1] not in MONTHS:
        return None
    return date(int(d[3]), MONTHS.index(d[1]) + 1, int(d[2])), int(t[1])


# ---------------------------------------------------------------- weather data

class Weather:
    def __init__(self, fetch, cities):
        self.fetch, self.cities = fetch, cities
        self.issued, self.forecasts, self.previous = None, {}, {}
        self.hourly_run, self.hourly = None, {}
        self.grid = {}

    def refresh_forecast(self, now):
        """Load the newest full NBM run if we don't hold it, keeping the run before it."""
        first = self.issued is None
        self.load_newest(now)
        if first and self.issued:
            newest = self.issued, self.forecasts
            self.issued = None
            self.load_newest(newest[0] - timedelta(hours=1))
            self.previous = self.forecasts if self.issued else {}
            self.issued, self.forecasts = newest

    def load_newest(self, now):
        t = now.replace(minute=0, second=0, microsecond=0)
        for back in range(0, 25):
            c = t - timedelta(hours=back)
            if c.hour not in NBM_CYCLES:
                continue
            if self.issued and c <= self.issued:
                return
            url = f"{NBM}/blend.{c:%Y%m%d}/{c:%H}/text/blend_nbptx.t{c:%H}z"
            try:
                text = self.fetch.raw(url, timeout=120).decode("latin-1")
            except ConnectionError:
                continue    # not published yet
            found = parse_nbp(text, [x["station"] for x in self.cities.values()])
            if found:
                self.previous = self.forecasts
                self.issued, self.forecasts = c, found
                say(f"Forecast loaded: {c:%b %d %H}z run, {len(found)} cities")
                return

    def rest_of_day(self, station, now):
        """3-hourly temperature forecast from the newest full NBM run, at most 11 hours old."""
        if self.issued and self.hourly_run != self.issued:
            c = self.issued
            url = f"{NBM}/blend.{c:%Y%m%d}/{c:%H}/text/blend_nbstx.t{c:%H}z"
            self.hourly = parse_nbs(self.fetch.raw(url, timeout=120).decode("latin-1"),
                                    [x["station"] for x in self.cities.values()])
            self.hourly_run = c
        fresh = self.hourly_run and now - self.hourly_run < timedelta(hours=11)
        return self.hourly.get(station) if fresh else None

    def official_high_so_far(self, city, day, after):
        """High from the climate report for `day`, if one came out after `after`. (high, issued)"""
        got = self.fetch.json(f"{NWS}/products/types/CLI/locations/{city['cli']}").get("@graph", [])
        for p in sorted(got, key=lambda p: p["issuanceTime"], reverse=True):
            issued = parse_time(p["issuanceTime"])
            if issued < after:
                return None
            parsed = parse_cli(self.fetch.json(f"{NWS}/products/{p['id']}").get("productText", ""))
            if parsed and parsed[0] == day:
                return parsed[1], issued
        return None

    def readings_since(self, city, since):
        q = urllib.parse.urlencode({"start": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
        return self.fetch.json(f"{NWS}/stations/{city['station']}/observations?{q}").get("features", [])

    def highest_reading_since(self, city, since):
        c = [f["properties"]["temperature"]["value"] for f in self.readings_since(city, since)]
        c = [x * 9 / 5 + 32 for x in c if x is not None]
        return max(c) if c else None

    def warmest_hour_left(self, city, now, end):
        key = city["station"]
        if key not in self.grid:
            p = self.fetch.json(f"{NWS}/points/{city['lat']},{city['lon']}")
            self.grid[key] = p["properties"]["forecastHourly"]
        temps = [p["temperature"] for p in self.fetch.json(self.grid[key])["properties"]["periods"]
                 if parse_time(p["endTime"]) > now and parse_time(p["startTime"]) < end]
        return max(temps) if temps else None


# ---------------------------------------------------------------- paper account

class Account:
    COLS = ["ticker", "city", "range", "side", "contracts", "ask", "cost", "fee", "bought_at", "why",
            "result", "official_high", "settled_at", "pnl", "balance_after"]

    def __init__(self, folder, start):
        os.makedirs(folder, exist_ok=True)
        self.path = os.path.join(folder, "paper_state.json")
        self.csv = os.path.join(folder, "trades.csv")
        if os.path.exists(self.path):
            with open(self.path) as f:
                self.s = json.load(f)
        else:
            self.s = {"start": start, "cash": start, "open": [], "trades": [], "waiting": []}

    def save(self):
        with open(self.path + ".tmp", "w") as f:
            json.dump(self.s, f, indent=1)
        os.replace(self.path + ".tmp", self.path)

    @property
    def balance(self):
        """Cash plus what the open bets cost."""
        return round(self.s["cash"] + sum(p["cost"] for p in self.s["open"]), 2)

    def bets(self):
        return len(self.s["open"]) + len(self.s["trades"]) + len(self.s["waiting"])

    def has_event(self, ticker):
        ev = ticker.rsplit("-", 1)[0]
        return any(p["ticker"].rsplit("-", 1)[0] == ev 
                   for p in self.s["open"] + self.s["trades"] + self.s["waiting"])

    def buy(self, city, m, side, n, ask, rate, why, now):
        cost, f = round(n * ask / 100, 2), fee(n, ask, rate)
        if n < 1 or cost + f > self.s["cash"]:
            return None
        self.s["cash"] = round(self.s["cash"] - cost - f, 2)
        pos = {"ticker": m["ticker"], "city": city, "range": m.get("yes_sub_title", ""), "side": side,
               "contracts": n, "ask": ask, "cost": cost, "fee": f,
               "bought_at": now.isoformat(timespec="seconds"), "why": why}
        self.s["open"].append(pos)
        self.save()
        return pos

    def settle(self, pos, result, high, now):
        paid = pos["contracts"] * (result == pos["side"])
        self.s["cash"] = round(self.s["cash"] + paid, 2)
        self.s["open"].remove(pos)
        t = dict(pos, result=result, official_high=high, settled_at=now.isoformat(timespec="seconds"),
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


class PatientLow:
    """patient_no_low and the strats built on it: on daily-low markets, offer to buy No 1c above the best
    bid when that is 92 to 98c, re-priced every hour. Nothing is bought unless someone really sells to us:
    fills are read from Kalshi's public trades, up to the number of contracts they sold.
    Skips a range if the rest-of-day forecast comes within `cold_margin_f` of it, because an evening cold
    front can still pull the day's low down. Optional settings in config.json:
      min_gap         only when bid and ask are at least this many cents apart (default 2)
      calm_cents      only when the asking price moved less than this in two hours
      yes_last_hour   also offer to buy Yes until this hour, unless the evening could drop below the range"""
    def __init__(self, bot, strat):
        self.bot, self.strat, self.acct, self.s = bot, strat, bot.acct[strat], bot.cfg["strategies"][strat]
        self.acct.s.setdefault("offers", {})
        self.acct.s.setdefault("budget", {})
        self.before = {}    # (ticker, hour) -> asking price two hours earlier

    def step(self, name, city, markets, hour, now, midnight, points, trades):
        s = self.s
        for m in markets:
            for side in ("no", "yes") if "yes_last_hour" in s else ("no",):
                key = m["ticker"] if side == "no" else m["ticker"] + " yes"
                self.collect(name, m, side, key, now, trades)
                last = s["last_hour"] if side == "no" else s["yes_last_hour"]
                risky = cold_evening if side == "no" else drops_out
                if s["first_hour"] <= hour < last and not risky(m, points, now, midnight, s["cold_margin_f"]):
                    self.offer(city, m, side, key, hour, now, midnight)
                else:
                    self.acct.s["offers"].pop(key, None)
        self.acct.save()

    def offer(self, city, m, side, key, hour, now, midnight):
        s, st = self.s, self.acct.s
        if key in st["offers"] and st["offers"][key]["hour"] == int(hour):
            return
        st["offers"].pop(key, None)
        yes_ask, yes_bid = dollars_to_cents(m.get("yes_ask_dollars")), dollars_to_cents(m.get("yes_bid_dollars"))
        if not yes_ask or not yes_bid or yes_ask >= 100:
            return
        bid, ask = (yes_bid, yes_ask) if side == "yes" else (100 - yes_ask, 100 - yes_bid)
        price = min(bid + 1, ask - 1)
        event = m["ticker"].rsplit("-", 1)[0]
        full = event not in st["budget"] and len(st["budget"]) >= self.bot.cfg["stop_after_trades"]
        if ask - bid >= s.get("min_gap", 2) and s["min_price"] <= price <= s["max_price"] and not full \
                and self.calm(city, m, yes_ask, midnight + timedelta(hours=int(hour))):
            st["offers"][key] = {"price": round(price, 2), "hour": int(hour), "seen": now.timestamp()}

    def calm(self, city, m, yes_ask, hour_start):
        """Is the asking price close to where it was two hours before this hour began?"""
        if "calm_cents" not in self.s:
            return True
        key, t = (m["ticker"], hour_start), int(hour_start.timestamp()) - 7200
        if key not in self.before:
            try:
                got = self.bot.fetch.kalshi(f"/series/{city['low_series']}/markets/{m['ticker']}/candlesticks",
                                            start_ts=t - 6 * 3600, end_ts=t, period_interval=60)
            except ConnectionError as e:
                say(f"[{self.strat}] No earlier price for {m['ticker']}: {e}")
                return False    # stay out and ask again next pass
            hours = [c for c in got.get("candlesticks") or [] if c["end_period_ts"] <= t]
            self.before[key] = dollars_to_cents(hours[-1]["yes_ask"].get("close_dollars")) if hours else None
        old = self.before[key]
        return bool(old) and old < 100 and abs(yes_ask - old) < self.s["calm_cents"]

    def collect(self, name, m, side, key, now, trades):
        st, tk = self.acct.s, m["ticker"]
        o = st["offers"].get(key)
        if not o:
            return
        event, last = tk.rsplit("-", 1)[0], o["seen"]
        for t in sorted(trades(tk), key=lambda t: t["created_time"]):
            when = parse_time(t["created_time"]).timestamp()
            if when <= o["seen"]:
                continue
            last = max(last, when)
            paid = dollars_to_cents(t["yes_price_dollars"])
            if t["taker_side"] == side or (paid if side == "yes" else 100 - paid) > o["price"]:
                continue
            left = st["budget"].setdefault(event, round(st["cash"] * self.bot.cfg["stake_fraction"], 2))
            n = min(int(min(left, st["cash"]) / (o["price"] / 100)), int(float(t["count_fp"])))
            if n < 1:
                continue
            pos = self.acct.buy(name, m, side, n, o["price"], 0, "patient offer taken", now)
            if pos:
                st["budget"][event] = round(left - pos["cost"], 2)
                say(f"[{self.strat}] FILLED {side.upper()} {name} {pos['range']} x{n} at {o['price']:g}c")
        o["seen"] = last


# ---------------------------------------------------------------- the bot

class Bot:
    def __init__(self, cfg, data_dir, fetch=None):
        self.cfg, self.fetch = cfg, fetch or Fetcher()
        self.dir = os.path.join(data_dir, cfg["round"])
        self.weather = Weather(self.fetch, cfg["cities"])
        self.acct = {n: Account(os.path.join(self.dir, n), cfg["starting_paper_balance"])
                     for n in cfg["run"]}
        self.patient = [PatientLow(self, n) for n in cfg["run"] if n in PATIENT_LOW]
        self.asks = []    # [(time, {ticker: yes ask})] for the last two hours or so
        self.started = utcnow()
        self.last_snapshot = None
        self.errors = {}

    def step(self, now=None):
        now = now or utcnow()
        self.errors = {}
        self.settle(now)
        self.weather.refresh_forecast(now)
        self.asks = [x for x in self.asks if now - x[0] < timedelta(hours=2, minutes=20)] + [(now, {})]
        snapshot = (self.last_snapshot is None or
                    (now - self.last_snapshot).total_seconds() >= self.cfg["snapshot_interval_seconds"])
        rows = []
        for name, city in self.cfg["cities"].items():
            try:
                markets = self.fetch.kalshi("/markets", series_ticker=city["series"],
                                            status="open", limit=200).get("markets", [])
                rows += self.check_city(name, city, markets, now)
                if (self.patient or "morning_low" in self.acct) and not self.over(city, now):
                    self.check_low(name, city, now)
            except (ConnectionError, KeyError, ValueError, TypeError) as e:
                self.errors[name] = f"{type(e).__name__}: {e}"[:200]
        if snapshot and rows:
            self.last_snapshot = now
            with open(os.path.join(self.dir, f"prices_{self.started:%Y%m%d_%H%M}.csv"), "a",
                      newline="") as f:
                csv.writer(f).writerows(rows)
        for city, e in self.errors.items():
            say(f"SKIPPED {city} this pass: {e}")
        with open(os.path.join(self.dir, "health.json"), "w") as f:
            json.dump({"last_check": now.isoformat(timespec="seconds"),
                       "forecast_run": str(self.weather.issued), "markets_seen": len(rows),
                       "errors": self.errors}, f, indent=1)

    def settle(self, now):
        for name, a in self.acct.items():
            for pos in list(a.s["open"]):
                try:
                    m = self.fetch.kalshi(f"/markets/{pos['ticker']}")["market"]
                except (ConnectionError, KeyError, ValueError) as e:
                    say(f"Could not check {pos['ticker']}: {e}")
                    continue
                if m.get("result") in ("yes", "no"):
                    t = a.settle(pos, m["result"], m.get("expiration_value"), now)
                    say(f"[{name}] SETTLED {t['city']} {t['range']}: {t['result']} "
                        f"(high {t['official_high']}), P&L ${t['pnl']:+.2f}, balance ${a.balance:.2f}")

    def view(self, city, kind, day, midnight, hour, markets, now, chances=None, fc=None):
        """What the strats in strats.py get to see."""
        ms = []
        for m in markets:
            ask, bid = dollars_to_cents(m.get("yes_ask_dollars")), dollars_to_cents(m.get("yes_bid_dollars"))
            ms.append(dict(m, ask=ask if ask and ask < 100 else None, bid=bid if bid and bid < 100 else None))
            self.asks[-1][1][m["ticker"]] = ms[-1]["ask"]
        old = [a for t, a in self.asks if now - t >= timedelta(hours=1, minutes=50)]
        kw = {"earlier": old[-1] if old else {}}
        if chances and (now - self.weather.issued).total_seconds() < 14.5 * 3600:
            before = self.weather.previous.get(city["station"], {}).get(day)
            kw.update(chances=chances, mean=fc[0], prev_mean=before and before[0],
                      forecast_age=(now - self.weather.issued).total_seconds() / 3600 - 1.5)
        if 1 <= hour < 24 and {"too_hot_already", "peak_passed", "morning_low"} & set(self.acct):
            kw.update(read_day(self.weather.readings_since(city, midnight), midnight, now))
        return View(kind, hour, ms, wins, **kw)

    def try_ideas(self, name, v, now):
        for strat, rule in STRATS.items():
            a = self.acct.get(strat)
            if not a:
                continue
            for w in [w for w in a.s["waiting"] if w["ticker"] in {m["ticker"] for m in v.markets}]:
                m = next(m for m in v.markets if m["ticker"] == w["ticker"])
                if v.hour > PATIENT[strat]:
                    a.s["waiting"].remove(w)
                elif m["ask"] is not None and m["ask"] <= w["price"]:   # sellers came down to our offer
                    a.s["waiting"].remove(w)
                    self.buy(strat, name, m, m["ask"], w["why"], now, w["price"], fee_rate=0)
                a.save()
            found = self.can_bet(strat, [(v.markets[0],)]) and rule(v)
            if not found:
                continue
            m, side, limit, why = found
            if strat in PATIENT:
                a.s["waiting"].append({"ticker": m["ticker"], "price": limit, "why": why})
                a.save()
            else:
                self.buy(strat, name, m, None, why, now, limit, side)

    def check_low(self, name, city, now):
        local = now + timedelta(hours=city["utc_offset"])
        if not 8 <= local.hour <= 14:
            return
        markets = self.fetch.kalshi("/markets", series_ticker=city["low_series"], status="open",
                                    limit=200).get("markets", [])
        markets = [m for m in markets if event_date(m["ticker"]) == local.date()]
        if markets:
            midnight = datetime(local.year, local.month, local.day,
                                tzinfo=timezone(timedelta(hours=city["utc_offset"])))
            hour = (now - midnight).total_seconds() / 3600
            if "morning_low" in self.acct:
                self.try_ideas(name, self.view(city, "low", local.date(), midnight, hour, markets, now), now)
            if self.patient:
                points, seen = self.weather.rest_of_day(city["station"], now), {}

                def trades(tk):    # one download per market and pass, shared by all the strats
                    if tk not in seen:
                        since = min(o["seen"] for p in self.patient for k, o in p.acct.s["offers"].items()
                                    if k.split()[0] == tk)
                        seen[tk] = self.fetch.kalshi("/markets/trades", ticker=tk, limit=1000,
                                                     min_ts=int(since)).get("trades", [])
                    return seen[tk]
                for p in self.patient:
                    p.step(name, city, markets, hour, now, midnight, points, trades)

    def check_city(self, name, city, markets, now):
        rows, by_day = [], {}
        for m in markets:
            by_day.setdefault(event_date(m["ticker"]), []).append(m)
        for day, ms in by_day.items():
            if day is None:
                continue
            fc = self.weather.forecasts.get(city["station"], {}).get(day)
            s = self.cfg["strategies"].get("forecast")
            chances = temp_chances(*fc, s) if fc and s else None
            priced = [(m, dollars_to_cents(m.get("yes_ask_dollars")),
                       chance(m, chances) if chances else None) for m in ms]
            rows += [[now.isoformat(timespec="seconds"), m["ticker"], m.get("yes_bid_dollars"),
                      m.get("yes_ask_dollars"), m.get("yes_ask_size_fp"), m.get("volume_fp"),
                      "" if p is None else round(p, 3)] for m, _, p in priced]
            # Weather days run on standard time all year, midnight to midnight.
            midnight = datetime(day.year, day.month, day.day,
                                tzinfo=timezone(timedelta(hours=city["utc_offset"])))
            hour = (now - midnight).total_seconds() / 3600
            if chances:
                self.try_forecast(name, priced, hour, fc, now)
            self.try_late_day(name, city, priced, day, midnight, hour, now)
            if set(STRATS) & set(self.acct):
                self.try_ideas(name, self.view(city, "high", day, midnight, hour, ms, now, chances, fc), now)
        return rows

    def over(self, city, now):
        """Is the test's last day behind us in this city? No new bets then, but open ones still settle."""
        return (now + timedelta(hours=city["utc_offset"])).date() > date.fromisoformat(self.cfg["last_day"])

    def finished(self, now=None):
        return all(self.over(c, now or utcnow()) for c in self.cfg["cities"].values()) and \
            not any(a.s["open"] for a in self.acct.values())

    def can_bet(self, strat, priced):
        a = self.acct.get(strat)
        day = event_date(priced[0][0]["ticker"])
        return a and day <= date.fromisoformat(self.cfg["last_day"]) and a.bets() < self.cfg["stop_after_trades"] and not a.has_event(priced[0][0]["ticker"])

    def try_forecast(self, name, priced, hour, fc, now):
        s = self.cfg["strategies"]["forecast"]
        age = (now - self.weather.issued).total_seconds() / 3600
        if hour >= s["last_entry_hour"] or age > s["max_forecast_age_hours"] or \
                not self.can_bet("forecast", priced):
            return
        rate, best = self.cfg["taker_fee_rate"], None
        for m, ask, p in priced:
            if ask is None or not s["min_ask_cents"] <= ask <= s["max_ask_cents"]:
                continue
            edge = p * 100 - ask - rate * ask * (1 - ask / 100)
            if edge >= s["min_edge_cents"] and (best is None or edge > best[0]):
                best = (edge, m, ask, p)
        if best:
            edge, m, ask, p = best
            self.buy("forecast", name, m, ask, f"forecast high {fc[0]}F give or take {fc[1]}, "
                     f"our chance {p:.0%}, edge {edge:.0f}c at the best price", now, highest_worthwhile(p, s, rate))

    def try_late_day(self, name, city, priced, day, midnight, hour, now):
        s = self.cfg["strategies"].get("late_day")
        if not s or not s["first_entry_hour"] <= hour < 24 or not self.can_bet("late_day", priced):
            return
        got = self.weather.official_high_so_far(city, day, midnight + timedelta(hours=14))
        if not got:
            return
        high, issued = got
        # Readings are rounded to whole Celsius, so allow 1F of slack before calling it a new high.
        latest = self.weather.highest_reading_since(city, issued - timedelta(hours=2))
        ahead = self.weather.warmest_hour_left(city, now, midnight + timedelta(hours=24))
        if latest is None or ahead is None or latest > high + 1 or \
                ahead > high - s["cooling_margin_f"]:
            return
        for m, ask, _ in priced:
            if wins(m, high) and ask is not None and s["min_ask_cents"] <= ask <= s["max_ask_cents"]:
                self.buy("late_day", name, m, ask, f"official high so far {high}F, warmest hour left "
                         f"{ahead}F", now, s["max_ask_cents"])

    def buy(self, strat, name, m, ask, why, now, limit, side="yes", fee_rate=None):
        a, budget = self.acct[strat], self.acct[strat].s["cash"] * self.cfg["stake_fraction"]
        n, avg = fill(offers(self.fetch.kalshi(f"/markets/{m['ticker']}/orderbook"), side), budget, limit)
        if not n or n * avg / 100 < budget * self.cfg["min_fill_fraction"]:
            return    # too little on offer to be a real bet; look again next pass
        rate = self.cfg["taker_fee_rate"] if fee_rate is None else fee_rate
        pos = a.buy(name, m, side, n, avg, rate, why, now)
        if pos:
            say(f"[{strat}] BUY {side.upper()} {name} {pos['range']} x{n} at {avg:g}c average (${pos['cost']:.2f}): {why}")

    def run(self, minutes, save):
        end, saved, last = time.time() + minutes * 60, 0, None
        while True:
            self.step()
            wait = min(self.cfg["check_interval_seconds"], end - time.time())
            state = [(a.bets(), a.s["cash"]) for a in self.acct.values()]
            if state != last or wait <= 0 or time.time() - saved > 1800:   # on any bet, else half-hourly
                save()
                saved, last = time.time(), state
            if self.finished():
                save()
                say("The test is over and every bet has settled.")
                if os.environ.get("GITHUB_OUTPUT"):    # tells the workflow not to start another run
                    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                        f.write("finished=true\n")
                return
            if wait <= 0:
                return
            time.sleep(wait)

    def report(self):
        lines = ["| Strat | Balance | Total profit | Settled | Won | Open bets |", "|---|---|---|---|---|---|"]
        for n, a in sorted(self.acct.items(), key=lambda x: -x[1].balance):
            t = a.s["trades"]
            lines.append(f"| {n} | ${a.balance:,.2f} | ${a.balance - a.s['start']:+,.2f} | {len(t)} | "
                         f"{sum(x['pnl'] > 0 for x in t)} | {len(a.s['open'])} |")
        return "\n".join(lines)


def git_save(folder):
    """Commit and push the results folder (its own checkout of the weather-results branch)."""
    def git(*a):
        return subprocess.run(["git", "-C", folder, *a], capture_output=True, text=True)
    git("add", "-A")
    if git("diff", "--cached", "--quiet").returncode == 0:
        return
    git("commit", "-m", f"weather bot results {utcnow():%Y-%m-%dT%H:%MZ}")
    r = git("push")
    if r.returncode:
        say(f"Saving to GitHub failed, will retry next pass: {r.stderr.strip()[-200:]}")


def main():
    ap = argparse.ArgumentParser(description="Kalshi weather paper bot")
    ap.add_argument("--minutes", type=float, default=330)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--git-save", action="store_true")
    ap.add_argument("--data-dir", default=os.path.join(HERE, "data"))
    a = ap.parse_args()
    with open(os.path.join(HERE, "config.json")) as f:
        bot = Bot(json.load(f), a.data_dir)
    if not a.report:
        bot.run(0 if a.once else a.minutes, (lambda: git_save(a.data_dir)) if a.git_save else (lambda: None))
    print(bot.report())


if __name__ == "__main__":
    main()
