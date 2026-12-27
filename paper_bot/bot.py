"""
Kalshi 15-minute market auto-trader -- PAPER TRADING ONLY.

What it does, every loop:
  1. For each series in config.json (default: KXBTC15M = Bitcoin 15-min),
     find the market that closes next.
  2. Only when 3:00 or less is left (and more than 0:30), look at the asks.
     If exactly one side (Yes or No) costs >= 81c (and <= 97.5c), "buy" that
     side with 10% of the paper balance. Otherwise re-check in 15 seconds.
     One trade per market. If it never qualifies, the market is skipped.
  3. While holding: if the side's bid (what you could sell for) drops below
     65c, sell immediately at the bid = stop loss.
  4. After the market closes, read Kalshi's official result and settle:
     $1.00 per contract if your side won, $0 if it lost.

No real money is ever used. The bot only READS public market data from
Kalshi (no API key needed) and keeps a pretend balance in data/paper_state.json.

Run:   python bot.py                 (runs until stopped)
       python bot.py --minutes 330   (stop after 330 minutes, for GitHub Actions)
       python bot.py --report        (print results so far)
       python bot.py --reset         (wipe paper account and start over)
"""

import argparse
import csv
import gzip
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone

import signals as sig

HERE = os.path.dirname(os.path.abspath(__file__))


# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------

def load_config(path=None):
    path = path or os.path.join(HERE, "config.json")
    with open(path) as f:
        cfg = json.load(f)
    if not os.path.isabs(cfg["data_dir"]):
        cfg["data_dir"] = os.path.join(HERE, cfg["data_dir"])
    os.makedirs(cfg["data_dir"], exist_ok=True)
    return cfg


def strategy_dir(base, name):
    """data/<round>/<name>. A new round gives every strategy a fresh $1,000 and keeps the old results."""
    return os.path.join(base["data_dir"], base.get("round") or "", name)


def build_strategies(base):
    """One config per strategy: base settings + that strategy's overrides,
    each with its own data folder."""
    out = []
    for s in base.get("strategies") or [{"name": "main", "overrides": {}}]:
        c = {k: v for k, v in base.items() if k != "strategies"}
        c.update(s.get("overrides", {}))
        c["name"] = s["name"]
        c["description"] = s.get("description", "")
        c["data_dir"] = strategy_dir(base, s["name"])
        os.makedirs(c["data_dir"], exist_ok=True)
        out.append(c)
    return out


def book_quote(book):
    """Best prices from an order book: {yes_bid, yes_ask, no_bid, no_ask} in cents."""
    yb = book["yes"][0][0] if book["yes"] else None
    nb = book["no"][0][0] if book["no"] else None
    return {"yes_bid": yb, "no_bid": nb,
            "yes_ask": None if nb is None else round(100 - nb, 2),
            "no_ask": None if yb is None else round(100 - yb, 2)}


class CachedData:
    """Shares Kalshi data between all strategies and keeps requests to a minimum.

    IMPORTANT: Kalshi's market summary (GET /markets) only refreshes its prices about
    every 15 seconds. The ORDER BOOK is live. So each tick:
      - prices come from the live order book of every market the bot cares about
        (the current market of each coin + anything held), and every strategy decides
        AND fills from that same snapshot;
      - the market summary (close time, target, result) is re-read every 5 seconds,
        in one batched request.
    Finding which market is current happens every 30 seconds or when a market closes."""
    def __init__(self, inner, ttl=3.0, discover_every=30, summary_every=5, book_ttl=3.0, background=False):
        self.inner, self.ttl = inner, ttl
        self.discover_every, self.summary_every, self.book_ttl = discover_every, summary_every, book_ttl
        self.cache = {}        # ("m", ticker) -> (fetched_at, market dict with live prices)
        self.summary = {}      # ticker -> (fetched_at, market summary from GET /markets)
        self.books = {}        # ticker -> (fetched_at, order book)
        self.current = {}      # series -> (discovered_at, [open markets])
        self.wanted = {}       # ticker -> last time someone asked for it
        self.series = []
        self.batch_books_ok = True
        self.requests = 0
        self.pool = None
        self.background = background   # True: slow lookups never hold up the live prices
        self.jobs = {}         # name -> running background lookup
        self.job_started = {}  # name -> when it was last started
        self.batch_retry_at = 0
        self.stats = {"ticks": 0, "book_ages": 0.0, "book_reads": 0, "live_reads": 0, "book_errors": 0}

    def _cached(self, key, fn):
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        val = fn()
        self.cache[key] = (time.time(), val)
        return val

    def _with_live_prices(self, ticker, m):
        hit = self.books.get(ticker)
        self.stats["book_reads"] += 1
        if not hit or time.time() - hit[0] > self.book_ttl:
            return m
        age = time.time() - hit[0]
        m = {k: v for k, v in m.items() if not k.endswith(("_bid_dollars", "_ask_dollars"))}
        m.update(book_quote(hit[1]))
        m["_live"] = True
        m["_book_age"] = round(age, 2)
        self.stats["live_reads"] += 1
        self.stats["book_ages"] += age
        return m

    def _fetch_books(self, tickers):
        now = time.time()
        if not tickers:
            return
        missing = list(tickers)
        if not self.batch_books_ok and self.batch_retry_at and now >= self.batch_retry_at:
            self.batch_books_ok = True        # one hiccup shouldn't leave the whole run on the slow path
        if self.batch_books_ok and hasattr(self.inner, "orderbooks"):
            try:
                self.requests += 1
                got = self.inner.orderbooks(tickers)
                good = {t: b for t, b in got.items() if t in tickers and (b["yes"] or b["no"])}
                for t, b in good.items():
                    self.books[t] = (now, b)
                missing = [t for t in tickers if t not in good]
                if not good:
                    raise ConnectionError(f"batch order books returned nothing usable for {tickers}")
            except ConnectionError as e:
                if "429" in str(e):
                    raise
                self.batch_books_ok = False   # one at a time for the next minute
                self.batch_retry_at = now + 60
                self.note_error(f"batch order books not usable ({e}); switching to one request per market")
                missing = list(tickers)
            if not missing:
                return
        tickers = missing
        if hasattr(self.inner, "orderbook"):
            # all at the same time, so the slowest one sets the pace (not the sum of all)
            from concurrent.futures import ThreadPoolExecutor
            if self.pool is None:
                self.pool = ThreadPoolExecutor(max_workers=6)
            futs = {t: self.pool.submit(self.inner.orderbook, t) for t in tickers}
            for t, f in futs.items():
                self.requests += 1
                try:
                    self.books[t] = (time.time(), f.result(timeout=5))
                except ConnectionError as e:
                    if "429" in str(e):
                        raise
                    self.stats["book_errors"] += 1
                    self.note_error(f"order book {t}: {e}")
                except Exception as e:
                    self.stats["book_errors"] += 1
                    self.note_error(f"order book {t}: {e.__class__.__name__}: {e}")

    def _lookup(self, name, fn, apply, retry=1.0):
        """Run a slow lookup (which markets exist, market summaries). In background mode it runs
        on its own thread and its answer is picked up on a later tick, so prices keep flowing."""
        if not self.background:
            self.requests += 1
            apply(fn())
            return
        job = self.jobs.get(name)
        if job:
            if not job.done():
                return
            del self.jobs[name]
            try:
                apply(job.result())
            except ConnectionError as e:
                if "429" in str(e):
                    raise
                self.note_error(f"{name}: {e}")
            return
        if time.time() - self.job_started.get(name, 0) < retry:
            return
        from concurrent.futures import ThreadPoolExecutor
        if getattr(self, "job_pool", None) is None:
            self.job_pool = ThreadPoolExecutor(max_workers=4)
        self.requests += 1
        self.job_started[name] = time.time()
        self.jobs[name] = self.job_pool.submit(fn)

    def _set_markets(self, series, markets):
        now = time.time()
        self.current[series] = (now, markets)
        for m in markets:
            self.summary[m["ticker"]] = (now, m)

    def _set_summaries(self, markets):
        now = time.time()
        for m in markets:
            self.summary[m["ticker"]] = (now, m)

    def refresh(self, series_list=None):
        """Call once per tick, before the strategies run."""
        now = time.time()
        self.stats["ticks"] += 1
        live = []   # markets that are open right now: these get live order-book prices
        for series in series_list or self.series:
            disc = self.current.get(series)
            closes = [parse_time(m.get("close_time")) for m in disc[1]] if disc else []
            closes = [c.timestamp() for c in closes if c]
            # Look again right away when a market closed, and every second while the next one
            # isn't listed yet (this used to wait up to 30s, so new markets were joined late).
            none_open = not any(c > now for c in closes)
            if (not disc or now - disc[0] > self.discover_every
                    or (closes and min(closes) < now)
                    or (none_open and now - disc[0] >= 1)
                    or f"markets {series}" in self.jobs):
                self._lookup(f"markets {series}", lambda s=series: self.inner.open_markets(s),
                             lambda got, s=series: self._set_markets(s, got))
            open_now = [m for m in self.current.get(series, (0, []))[1]
                        if (parse_time(m.get("close_time")) or now_utc()).timestamp() > now]
            if open_now:
                cur = min(open_now, key=lambda m: m.get("close_time") or "")
                live.append(cur["ticker"])
                self.wanted.setdefault(cur["ticker"], now)
        self.wanted = {t: ts for t, ts in self.wanted.items() if now - ts < 120}

        # market summaries (close time, target, result): every few seconds, one request
        stale = [t for t in sorted(self.wanted)
                 if now - self.summary.get(t, (0, None))[0] >= self.summary_every]
        batch = getattr(self.inner, "markets_by_ticker", None)
        if batch and (stale or "summaries" in self.jobs):
            try:
                self._lookup("summaries", lambda: batch(stale), self._set_summaries)
            except ConnectionError as e:
                if "429" in str(e):
                    raise

        # live prices: order books for open markets anyone cares about
        for t in self.wanted:
            sm = self.summary.get(t, (0, {}))[1]
            ct = parse_time(sm.get("close_time")) if sm else None
            if t not in live and ct and ct.timestamp() > now:
                live.append(t)
        self._fetch_books(live)
        for t in set(live) | set(self.wanted):
            if t in self.summary:
                self.cache[("m", t)] = (now, self._with_live_prices(t, self.summary[t][1]))

    def open_markets(self, series):
        if series not in self.series:
            self.series.append(series)
        disc = self.current.get(series)
        if not disc and self.background:
            return []             # still being looked up; next tick has it
        if not disc:
            return self._cached(("open", series), lambda: self.inner.open_markets(series))
        return [self.cache.get(("m", m["ticker"]), (0, m))[1] for m in disc[1]]

    def market(self, ticker):
        self.wanted[ticker] = time.time()
        hit = self.cache.get(("m", ticker))
        if hit and hit[1].get("_live") and time.time() - hit[0] <= self.book_ttl:
            return hit[1]     # this tick's live prices: never swap them for the 15s-old summary
        return self._cached(("m", ticker), lambda: self.inner.market(ticker))

    def note_error(self, msg):
        self.last_error = msg
        n = self.stats.get("errors_printed", 0)
        if n < 20:            # print the first 20 problems so they show up in the log
            say("DATA PROBLEM: " + msg)
            self.stats["errors_printed"] = n + 1

    def health(self):
        st = dict(self.stats)
        st["live_share"] = round(st["live_reads"] / st["book_reads"], 3) if st["book_reads"] else None
        st["avg_book_age_s"] = round(st["book_ages"] / st["live_reads"], 2) if st["live_reads"] else None
        st["last_error"] = getattr(self, "last_error", None)
        st["batch_order_books_allowed"] = self.batch_books_ok
        n, secs = getattr(self.inner, "req_count", 0), getattr(self.inner, "req_seconds", 0.0)
        st["kalshi_requests"] = n
        st["avg_request_ms"] = round(1000 * secs / n) if n else None
        st.pop("book_ages")
        return st

    def orderbook(self, ticker):
        """The same order book the decision was made from (if fresh), so fills match decisions."""
        hit = self.books.get(ticker)
        if hit and time.time() - hit[0] <= self.book_ttl:
            return hit[1]
        return self.inner.orderbook(ticker)


def now_utc():
    return datetime.now(timezone.utc)


def parse_time(s):
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# ----------------------------------------------------------------------------
# Kalshi public market data (read-only, no login)
# ----------------------------------------------------------------------------

class KalshiData:
    """Kalshi's public REST API. Keeps one HTTPS connection open per server
    (keep-alive) instead of reconnecting every request, which saves ~100-300ms."""
    def __init__(self, base_urls, timeout=2.5):
        self.base_urls = list(base_urls)
        self.timeout = timeout
        self.conns = {}          # (thread, host) -> connection (one per thread: they can't be shared)
        self.req_count = 0
        self.req_seconds = 0.0
        # behind a proxy (e.g. some sandboxes), plain urllib handles it; GitHub has none
        self.use_urllib = bool(os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"))

    def _get_keepalive(self, base, path_query):
        import http.client
        import threading
        u = urllib.parse.urlsplit(base)
        key = (threading.get_ident(), u.netloc)
        conn = self.conns.get(key)
        if conn is None:
            conn = http.client.HTTPSConnection(u.netloc, timeout=self.timeout)
        try:
            conn.request("GET", u.path + path_query, headers={
                "Accept": "application/json", "User-Agent": "paper-bot/1.0", "Connection": "keep-alive"})
            r = conn.getresponse()
            body = r.read()
        except Exception:
            conn.close()
            self.conns.pop(key, None)
            raise
        self.conns[key] = conn
        if r.status == 429:
            raise ConnectionError("Kalshi rate limit (429): slowing down")
        if r.status >= 400:
            raise urllib.error.URLError(f"HTTP {r.status}")
        return json.loads(body.decode())

    def _get(self, path, params=None):
        started = time.time()
        try:
            return self._get_any(path, params)
        finally:
            self.req_count += 1
            self.req_seconds += time.time() - started

    def _get_any(self, path, params=None):
        query = ("?" + urllib.parse.urlencode(params, doseq=True, safe=",")) if params else ""
        last_err = None
        for base in self.base_urls:
            try:
                if not self.use_urllib:
                    return self._get_keepalive(base, path + query)
                req = urllib.request.Request(base + path + query, headers={
                    "Accept": "application/json", "User-Agent": "paper-bot/1.0"})
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode())
            except ConnectionError:
                raise
            except Exception as e:
                last_err = e
                continue
        raise ConnectionError(f"Kalshi API unreachable: {last_err}")

    def orderbooks(self, tickers):
        """Several order books in one request (GET /markets/orderbooks). Returns {ticker: book}.
        Raises if Kalshi doesn't allow it without a login; the caller then fetches one at a time."""
        # Kalshi wants this one as repeated parameters: ?tickers=A&tickers=B (not A,B)
        data = self._get("/markets/orderbooks", {"tickers": list(tickers)})
        out = {}
        for item in data.get("orderbooks") or []:
            t = item.get("ticker") or item.get("market_ticker")
            if t:
                out[t] = parse_book(item)
        if not out:
            raise ConnectionError("no order books in batch response")
        return out

    def markets_by_ticker(self, tickers):
        """Up to 100 markets in one request."""
        out = []
        for i in range(0, len(tickers), 100):
            data = self._get("/markets", {"tickers": ",".join(tickers[i:i + 100]),
                                          "limit": 100})
            out += data.get("markets", [])
        return out

    def open_markets(self, series_ticker):
        data = self._get("/markets", {"series_ticker": series_ticker,
                                      "status": "open", "limit": 100})
        return data.get("markets", [])

    def recent_results(self, series_ticker, hours=2):
        """[(ticker, close time, yes/no)] for markets that finished in the last few hours."""
        t = int(time.time())
        data = self._get("/markets", {"series_ticker": series_ticker, "limit": 100,
                                      "min_close_ts": t - int(hours * 3600), "max_close_ts": t})
        return [(m["ticker"], m["close_time"], m["result"].lower()) for m in data.get("markets", [])
                if (m.get("result") or "").lower() in ("yes", "no")]

    def market(self, ticker):
        return self._get(f"/markets/{urllib.parse.quote(ticker)}").get("market", {})

    def orderbook(self, ticker):
        return parse_book(self._get(f"/markets/{urllib.parse.quote(ticker)}/orderbook"))


def price_cents(m, key):
    """Read a price in cents. Handles both old (cents int) and new (dollars string) fields."""
    v = m.get(f"{key}_dollars")
    if v not in (None, ""):
        try:
            return round(float(v) * 100, 2)
        except ValueError:
            pass
    v = m.get(key)
    if v in (None, ""):
        return None
    return float(v)


def parse_book(raw):
    """Kalshi order book -> {"yes": [(price_cents, qty)], "no": [...]}: the BIDS on each side.
    (Asks for YES are the NO bids flipped: a NO bid at 12c = a YES ask at 88c.)"""
    book = {"yes": [], "no": []}
    fp = raw.get("orderbook_fp") or {}
    ob = raw.get("orderbook") or {}
    for side in ("yes", "no"):
        lv = fp.get(f"{side}_dollars")
        if lv:
            book[side] = [(round(float(p) * 100, 2), float(qty)) for p, qty in lv]
        elif ob.get(side):
            book[side] = [(float(p), float(qty)) for p, qty in ob[side]]
        book[side].sort(key=lambda x: -x[0])   # best bid first
    return book


def walk_buy(book, side, budget, max_price):
    """Buy as many contracts as `budget` dollars allows, cheapest asks first, never above
    max_price. Returns (contracts, average price in cents)."""
    other = "no" if side == "yes" else "yes"
    asks = sorted(((100 - p, qty) for p, qty in book[other]), key=lambda x: x[0])
    n = cost = 0.0
    for px, qty in asks:
        if px > max_price:
            break
        can = math.floor((budget - cost) / (px / 100))
        take = min(qty, can)
        if take <= 0:
            break
        n += take
        cost += take * px / 100
    n = int(n)
    return (n, round(cost / n * 100, 2)) if n else (0, None)


def walk_sell(book, side, n):
    """Sell n contracts into the bids, best first. Anything the book can't absorb is
    assumed sold 5c below the last level (conservative). Returns average price in cents."""
    left, got, last = n, 0.0, None
    for px, qty in book[side]:
        take = min(left, qty)
        got += take * px
        left -= take
        last = px
        if left <= 0:
            break
    if left > 0:
        fallback = max(1.0, (last if last is not None else 6) - 5)
        got += left * fallback
    return round(got / n, 2)


def quote(m):
    """Return {yes_ask, yes_bid, no_ask, no_bid} in cents (None/0 = nothing there)."""
    q = {k: price_cents(m, k) for k in ("yes_ask", "yes_bid", "no_ask", "no_bid")}
    # Fill missing sides from the mirror (a No bid at X == a Yes ask at 100-X)
    if q["no_ask"] is None and q["yes_bid"]:
        q["no_ask"] = 100 - q["yes_bid"]
    if q["no_bid"] is None and q["yes_ask"]:
        q["no_bid"] = 100 - q["yes_ask"]
    return q


# ----------------------------------------------------------------------------
# Pure trading rules (easy to unit test)
# ----------------------------------------------------------------------------

def taker_fee(contracts, price_cents, rate):
    """Kalshi taker fee: round_up(rate * C * P * (1-P)) to the next cent, in dollars."""
    p = price_cents / 100.0
    raw = rate * contracts * p * (1 - p)
    return math.ceil(raw * 100 - 1e-9) / 100.0


def pick_entry(q, cfg):
    """Decide which side to buy, or why not. Returns (side or None, reason)."""
    thr, cap = cfg["entry_threshold_cents"], cfg["max_entry_price_cents"]
    ya, na = q.get("yes_ask"), q.get("no_ask")
    if not ya and not na:
        return None, "empty order book"
    yes_ok = ya is not None and ya >= thr
    no_ok = na is not None and na >= thr
    if yes_ok and no_ok:
        return None, "both sides >= threshold (bad data?)"
    if not yes_ok and not no_ok:
        return None, f"no side >= {thr}c (yes ask {ya}, no ask {na})"
    side, ask = ("yes", ya) if yes_ok else ("no", na)
    if ask > cap:
        return None, f"{side} ask {ask}c above cap {cap}c"
    return side, f"{side} ask {ask}c >= {thr}c"


def contracts_for(balance, stake_fraction, ask_cents):
    stake = balance * stake_fraction
    return int(math.floor(stake / (ask_cents / 100.0)))


def stop_loss_hit(side, q, stop_cents):
    """True if the bid for our side is below the stop. Returns (hit, bid)."""
    bid = q.get(f"{side}_bid")
    if bid is None:
        return False, None
    return bid < stop_cents, bid


# ----------------------------------------------------------------------------
# Paper account (saved to disk so restarts / chained runs continue)
# ----------------------------------------------------------------------------

class PaperAccount:
    def __init__(self, cfg):
        self.cfg = cfg
        self.path = os.path.join(cfg["data_dir"], "paper_state.json")
        if os.path.exists(self.path):
            with open(self.path) as f:
                self.s = json.load(f)
        else:
            self.s = {"balance": cfg["starting_paper_balance"],
                      "starting_balance": cfg["starting_paper_balance"],
                      "positions": [],          # open positions
                      "trades": [],             # closed trades
                      "traded_markets": [],     # tickers already traded (one per market)
                      "consecutive_losses": 0,
                      "day": now_utc().date().isoformat(),
                      "day_start_balance": cfg["starting_paper_balance"],
                      "halted": None}
            self.save()

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.s, f, indent=2)
        os.replace(tmp, self.path)

    # -- state helpers --
    @property
    def balance(self):
        return self.s["balance"]

    def roll_day(self):
        today = now_utc().date().isoformat()
        if self.s["day"] != today:
            self.s["day"] = today
            self.s["day_start_balance"] = self.equity_estimate()
            if self.s["halted"] and self.s["halted"].startswith("daily"):
                self.s["halted"] = None
            self.save()

    def equity_estimate(self):
        # cash + cost basis of open positions (good enough for daily-limit math)
        return self.s["balance"] + sum(p["cost"] for p in self.s["positions"])

    def already_traded(self, ticker):
        return ticker in self.s["traded_markets"]

    def trades_in(self, ticker):
        return self.s["traded_markets"].count(ticker)

    def holding(self, ticker):
        return any(p["ticker"] == ticker for p in self.s["positions"])

    # -- actions --
    def buy(self, series, ticker, side, ask, close_time, stake_fraction=None,
            contracts=None, fee_rate=None, ideal_price=None, extra=None):
        n = contracts if contracts is not None else contracts_for(
            self.balance, stake_fraction or self.cfg["stake_fraction"], ask)
        if n < 1:
            return None
        cost = round(n * ask / 100.0, 2)
        rate = self.cfg["taker_fee_rate"] if fee_rate is None else fee_rate
        fee = taker_fee(n, ask, rate) if self.cfg["include_fees"] else 0.0
        self.s["balance"] = round(self.s["balance"] - cost - fee, 2)
        pos = {"series": series, "ticker": ticker, "side": side, "contracts": n,
               "entry_cents": ask, "cost": cost, "entry_fee": fee,
               "ideal_entry": ask if ideal_price is None else ideal_price, "entry_fee_rate": rate,
               "entered_at": now_utc().isoformat(), "close_time": close_time, **(extra or {})}
        self.s["positions"].append(pos)
        self.s["traded_markets"].append(ticker)
        self.s["traded_markets"] = self.s["traded_markets"][-500:]
        self.save()
        return pos

    def close(self, pos, exit_cents, how, ideal_exit=None):
        n = pos["contracts"]
        proceeds = round(n * exit_cents / 100.0, 2)
        fee = 0.0
        if not how.startswith("settled") and self.cfg["include_fees"]:
            fee = taker_fee(n, exit_cents, self.cfg["taker_fee_rate"])
        # Settlement has no fee on Kalshi
        self.s["balance"] = round(self.s["balance"] + proceeds - fee, 2)
        pnl = round(proceeds - fee - pos["cost"] - pos["entry_fee"], 2)
        # the same trade scored with simple fills: everything at the best listed price
        ie = pos.get("ideal_entry", pos["entry_cents"])
        ix = exit_cents if ideal_exit is None else ideal_exit
        simple_fees = 0.0
        if self.cfg["include_fees"]:
            simple_fees = taker_fee(n, ie, pos.get("entry_fee_rate", self.cfg["taker_fee_rate"]))
            if not how.startswith("settled"):
                simple_fees += taker_fee(n, ix, self.cfg["taker_fee_rate"])
        pnl_simple = round(n * (ix - ie) / 100 - simple_fees, 2)
        trade = dict(pos, exit_cents=exit_cents, exit_fee=fee, exit_how=how,
                     exited_at=now_utc().isoformat(), pnl=pnl, ideal_exit=ix,
                     pnl_simple=pnl_simple, balance_after=self.s["balance"])
        self.s["positions"].remove(pos)
        self.s["trades"].append(trade)
        self.s["consecutive_losses"] = self.s["consecutive_losses"] + 1 if pnl < 0 else 0
        self.save()
        return trade


# ----------------------------------------------------------------------------
# Logging
# ----------------------------------------------------------------------------

class Log:
    DECISION_COLS = ["time", "series", "ticker", "seconds_left", "yes_ask", "yes_bid",
                     "no_ask", "no_bid", "action", "reason", "balance"]
    TRADE_COLS = ["series", "ticker", "side", "contracts", "entry_cents", "cost",
                  "entry_fee", "entered_at", "exit_how", "exit_cents", "exit_fee",
                  "exited_at", "pnl", "balance_after", "ideal_entry", "ideal_exit", "pnl_simple"]
    MAX_DECISION_BYTES = 5_000_000   # GitHub refuses files over 100 MB; older rows stay in git history

    def __init__(self, cfg):
        d = cfg["data_dir"]
        self.decisions = os.path.join(d, "decisions.csv")
        self.trades = os.path.join(d, "trades.csv")
        for p, cols in ((self.decisions, self.DECISION_COLS), (self.trades, self.TRADE_COLS)):
            if not os.path.exists(p):
                with open(p, "w", newline="") as f:
                    csv.writer(f).writerow(cols)
        self.trim_decisions()

    def trim_decisions(self):
        """Keep only the newest half of the limit once the decision log grows past it."""
        if os.path.getsize(self.decisions) <= self.MAX_DECISION_BYTES:
            return
        with open(self.decisions, "rb") as f:
            header = f.readline()
            f.seek(-(self.MAX_DECISION_BYTES // 2), os.SEEK_END)
            f.readline()   # the seek lands inside a row: skip the rest of it
            newest = f.read()
        with open(self.decisions, "wb") as f:
            f.write(header + newest)

    def decision(self, **row):
        row.setdefault("time", now_utc().isoformat(timespec="seconds"))
        with open(self.decisions, "a", newline="") as f:
            csv.DictWriter(f, self.DECISION_COLS, extrasaction="ignore").writerow(row)

    def trade(self, t):
        with open(self.trades, "a", newline="") as f:
            csv.DictWriter(f, self.TRADE_COLS, extrasaction="ignore").writerow(t)


def say(msg):
    print(f"[{now_utc().strftime('%Y-%m-%d %H:%M:%S')}Z] {msg}", flush=True)


# ----------------------------------------------------------------------------
# The bot
# ----------------------------------------------------------------------------

class Bot:
    def __init__(self, cfg, data=None, state=None):
        self.cfg = cfg
        self.state = state
        self.data = data or KalshiData(cfg["api_base_urls"])
        self.acct = PaperAccount(cfg)
        self.log = Log(cfg)
        self.last_skip_logged = {}
        self.last_wait = {}
        self.pending = {}     # ticker -> resting limit order
        self.no_live = 0      # times this strategy waited because prices weren't live
        self.last_exit = {}   # ticker -> epoch of last sale (scalp cooldown)
        self.held = {}        # ticker -> how long the price has qualified (hold_seconds)
        self.name = cfg.get("name", "main")

    def say(self, msg):
        say(f"[{self.name}] {msg}")

    # one pass over everything; returns seconds to sleep before the next pass
    def step(self):
        self.acct.roll_day()
        sleep = self.cfg["idle_interval_seconds"]

        # 1) Manage open positions: stop loss + settlement
        for pos in list(self.acct.s["positions"]):
            sleep = min(sleep, self.manage_position(pos))

        # 2) Safety halts
        if self.check_halts():
            return sleep

        # 3) Look for entries
        for series in self.cfg["series"]:
            sleep = min(sleep, self.scan_series(series))
        return max(self.cfg.get("tick_seconds", 1), sleep)

    def manage_position(self, pos):
        cfg = self.cfg
        m = self.data.market(pos["ticker"])
        close = parse_time(pos["close_time"])
        secs_left = (close - now_utc()).total_seconds() if close else 0

        result = (m.get("result") or "").lower()
        if result in ("yes", "no"):
            won = result == pos["side"]
            t = self.acct.close(pos, 100 if won else 0, "settled_win" if won else "settled_loss")
            self.log.trade(t)
            self.log.decision(series=pos["series"], ticker=pos["ticker"], seconds_left=0,
                              action="SETTLE", reason=f"result={result}, pnl ${t['pnl']:+.2f}",
                              balance=self.acct.balance)
            self.say(f"SETTLED {pos['ticker']} {pos['side'].upper()} -> result {result.upper()} | "
                f"P&L ${t['pnl']:+.2f} | balance ${self.acct.balance:.2f}")
            return cfg["position_check_interval_seconds"]

        if secs_left > 0 and m.get("status", "open") in ("open", "active"):
            if cfg.get("require_live_prices") and not m.get("_live"):
                self.no_live += 1
                return cfg["position_check_interval_seconds"]   # no live prices: don't act this tick
            q = quote(m)
            info = self.state.info(pos["ticker"]) if self.state else {}
            held = (now_utc() - parse_time(pos["entered_at"])).total_seconds()
            ex = sig.exit_signal(cfg, pos, q, info, held)
            if ex:
                how, why = ex
                px = self.sell_price(pos, q)
                t = self.acct.close(pos, px, how, ideal_exit=q.get(f"{pos['side']}_bid"))
                self.last_exit[pos["ticker"]] = now_utc().timestamp()
                self.log.trade(t)
                self.log.decision(series=pos["series"], ticker=pos["ticker"],
                                  seconds_left=int(secs_left), action=how.upper(),
                                  reason=f"{why}; filled at {px}c", balance=self.acct.balance, **q)
                self.say(f"{how.upper().replace('_', ' ')} {pos['ticker']} {pos['side'].upper()} "
                         f"sold at {px}c ({why}) | P&L ${t['pnl']:+.2f} | balance ${self.acct.balance:.2f}")
            return cfg["position_check_interval_seconds"]

        # closed but not settled yet -> poll a bit slower
        return 10

    def sell_price(self, pos, q):
        """Average sale price. With realistic fills, walks the real order book."""
        bid = q.get(f"{pos['side']}_bid") or 1
        if not self.cfg.get("realistic_fills"):
            return bid
        try:
            return walk_sell(self.data.orderbook(pos["ticker"]), pos["side"], pos["contracts"])
        except Exception:
            return bid

    def buy_fill(self, ticker, side, q, stake):
        """(contracts, average price) for a market buy. With realistic fills, walks the
        real order book and never pays more than max_entry_slippage_cents over the ask."""
        ask = q[f"{side}_ask"]
        budget = self.acct.balance * (stake or self.cfg["stake_fraction"])
        if self.cfg.get("realistic_fills"):
            try:
                book = self.data.orderbook(ticker)
                limit = ask + self.cfg["max_entry_slippage_cents"]
                if self.cfg.get("max_fill_price_cents"):
                    limit = max(ask, min(limit, self.cfg["max_fill_price_cents"]))
                n, avg = walk_buy(book, side, budget, limit)
                if n:
                    return n, avg
            except Exception:
                pass
        return int(math.floor(budget / (ask / 100))), ask

    def check_halts(self):
        s, cfg = self.acct.s, self.cfg
        if s["halted"]:
            return True
        if cfg["stop_after_trades"] and len(s["trades"]) >= cfg["stop_after_trades"] and not s["positions"]:
            s["halted"] = f"done: reached {cfg['stop_after_trades']} trades"
        elif cfg["max_consecutive_losses"] and s["consecutive_losses"] >= cfg["max_consecutive_losses"]:
            s["halted"] = f"paused: {s['consecutive_losses']} losses in a row (run with --resume)"
        else:
            loss = s["day_start_balance"] - self.acct.equity_estimate()
            if cfg["daily_loss_limit_fraction"] and loss >= s["day_start_balance"] * cfg["daily_loss_limit_fraction"]:
                s["halted"] = f"daily loss limit hit (-${loss:.2f}); resumes tomorrow UTC"
        if s["halted"]:
            self.acct.save()
            self.say(f"HALTED: {s['halted']}")
            return True
        return False

    def scan_series(self, series):
        cfg = self.cfg
        markets = self.data.open_markets(series)
        now = now_utc()
        upcoming = [(parse_time(m.get("close_time")), m) for m in markets]
        upcoming = [(c, m) for c, m in upcoming if c and c > now]
        if not upcoming:
            return cfg["idle_interval_seconds"]
        close, m = min(upcoming, key=lambda x: x[0])
        ticker = m["ticker"]
        secs_left = (close - now).total_seconds()

        # pending limit order on this market?
        if ticker in self.pending:
            return self.check_limit(series, ticker, m, secs_left)

        max_n = cfg.get("max_trades_per_market", 1)
        if self.acct.holding(ticker) or self.acct.trades_in(ticker) >= max_n:
            return cfg["idle_interval_seconds"] if not self.acct.holding(ticker) else cfg["position_check_interval_seconds"]
        if now.timestamp() - self.last_exit.get(ticker, 0) < cfg.get("reentry_cooldown_seconds", 10):
            return cfg["check_interval_seconds"]

        if sig.in_skip_window(close, cfg.get("skip_times_et")):
            if self.last_skip_logged.get(ticker) != "news":
                self.last_skip_logged[ticker] = "news"
                self.log.decision(series=series, ticker=ticker, seconds_left=int(secs_left),
                                  action="SKIP_MARKET", reason="news / market-open time window",
                                  balance=self.acct.balance)
            return cfg["idle_interval_seconds"]

        if secs_left > cfg["entry_window_seconds"]:
            # sleep until the window opens (but not too long)
            return max(1, min(cfg["idle_interval_seconds"], secs_left - cfg["entry_window_seconds"]))

        if secs_left <= cfg["entry_cutoff_seconds"]:
            if self.last_skip_logged.get(ticker) != "cutoff" and not self.acct.trades_in(ticker):
                self.last_skip_logged[ticker] = "cutoff"
                self.log.decision(series=series, ticker=ticker, seconds_left=int(secs_left),
                                  action="SKIP_MARKET", reason="never qualified before cutoff",
                                  balance=self.acct.balance)
                self.say(f"SKIP {ticker}: never qualified before cutoff")
            return cfg["idle_interval_seconds"]

        # Inside the entry window: only ever decide on LIVE order-book prices
        if cfg.get("require_live_prices") and not m.get("_live"):
            self.no_live += 1
            return cfg["check_interval_seconds"]
        q = quote(m)
        info = self.state.info(ticker) if self.state else {}
        cfg = sig.adapt(cfg, q, info, close)
        side, reason, stake = sig.decide(cfg, q, info, pick_entry)
        blocked = sig.extra_filter(cfg, self.held, ticker, side, q, info, now.timestamp(), pick_entry)
        if blocked:
            side, reason = None, f"{reason}; {blocked}"
        if side:
            # re-fetch this market right before buying so the price is fresh
            fresh = self.data.market(ticker)
            if cfg.get("require_live_prices") and not fresh.get("_live"):
                self.no_live += 1
                return cfg["check_interval_seconds"]
            q = quote(fresh)
            side2, reason, stake = sig.decide(cfg, q, info, pick_entry)
            if side2 != side:
                side = None
                reason = "price moved on re-check: " + reason

        if not side:
            key = (q.get("yes_ask"), q.get("no_ask"))
            if self.last_wait.get(ticker) != key:   # only log when the price changes
                self.last_wait[ticker] = key
                self.log.decision(series=series, ticker=ticker, seconds_left=int(secs_left),
                                  action="WAIT", reason=reason, balance=self.acct.balance, **q)
            return cfg["check_interval_seconds"]

        if cfg.get("limit_improve_cents"):
            limit = max(1, q[f"{side}_ask"] - cfg["limit_improve_cents"])
            self.pending[ticker] = {"side": side, "limit": limit, "stake": stake,
                                    "placed": now.timestamp(), "close_time": m.get("close_time")}
            self.log.decision(series=series, ticker=ticker, seconds_left=int(secs_left),
                              action="LIMIT_PLACED", reason=f"{reason}; limit buy {side} @ {limit}c",
                              balance=self.acct.balance, **q)
            self.say(f"LIMIT ORDER {ticker} {side.upper()} @ {limit}c (ask was {q[f'{side}_ask']}c)")
            return cfg["check_interval_seconds"]

        top = q[f"{side}_ask"]
        n, ask = self.buy_fill(ticker, side, q, stake)
        extra = {}
        if cfg.get("adaptive"):
            extra = {"stop_cents": sig.stop_price(cfg, top), "warning_points": cfg["warning_points"]}
            reason += f"; {cfg['warning_points']} warning points, stop {extra['stop_cents']:g}c"
        pos = self.acct.buy(series, ticker, side, ask, m.get("close_time"), stake, contracts=n,
                            ideal_price=top, extra=extra)
        if not pos:
            self.log.decision(series=series, ticker=ticker, seconds_left=int(secs_left),
                              action="WAIT", reason="balance too small for 1 contract",
                              balance=self.acct.balance, **q)
            return cfg["check_interval_seconds"]
        self.log.decision(series=series, ticker=ticker, seconds_left=int(secs_left),
                          action=f"BUY_{side.upper()}",
                          reason=f"{reason}; {pos['contracts']} contracts, fee ${pos['entry_fee']:.2f}",
                          balance=self.acct.balance, **q)
        self.say(f"BUY {ticker} {side.upper()} x{pos['contracts']} @ {ask}c "
            f"(cost ${pos['cost']:.2f} + fee ${pos['entry_fee']:.2f}) | cash ${self.acct.balance:.2f}")
        return cfg["position_check_interval_seconds"]

    def check_limit(self, series, ticker, m, secs_left):
        """A resting limit order fills only if a seller comes down to our price."""
        cfg, o = self.cfg, self.pending[ticker]
        if cfg.get("require_live_prices") and not m.get("_live"):
            self.no_live += 1
            return cfg["check_interval_seconds"]
        q = quote(m)
        ask = q.get(f"{o['side']}_ask")
        if ask is not None and ask <= o["limit"]:
            del self.pending[ticker]
            pos = self.acct.buy(series, ticker, o["side"], o["limit"], o["close_time"], o["stake"],
                                fee_rate=cfg["maker_fee_rate"])
            if pos:
                self.log.decision(series=series, ticker=ticker, seconds_left=int(secs_left),
                                  action=f"BUY_{o['side'].upper()}", reason=f"limit order filled @ {o['limit']}c",
                                  balance=self.acct.balance, **q)
                self.say(f"LIMIT FILLED {ticker} {o['side'].upper()} x{pos['contracts']} @ {o['limit']}c "
                         f"| cash ${self.acct.balance:.2f}")
            return cfg["position_check_interval_seconds"]
        if now_utc().timestamp() - o["placed"] > cfg["limit_timeout_seconds"] or secs_left <= cfg["entry_cutoff_seconds"]:
            del self.pending[ticker]
            self.acct.s["traded_markets"].append(ticker)   # one try per market
            self.acct.save()
            self.log.decision(series=series, ticker=ticker, seconds_left=int(secs_left),
                              action="LIMIT_CANCELLED", reason=f"not filled at {o['limit']}c",
                              balance=self.acct.balance, **q)
            self.say(f"LIMIT CANCELLED {ticker}: nobody sold at {o['limit']}c")
        return cfg["check_interval_seconds"]

    def active(self):
        """False once this strategy is finished/paused and has nothing open."""
        h = self.acct.s["halted"]
        return not (h and not h.startswith("daily") and not self.acct.s["positions"])


class PriceRecorder:
    """Saves every market's prices once a second, plus how each market ended,
    so backtest.py can replay them later through any rules.
      data/prices/prices_<run start>.csv.gz   one row per market per second
      data/prices/results.csv                 ticker, close time, YES/NO result"""
    COLS = ["time", "series", "ticker", "close_time", "seconds_left",
            "yes_bid", "yes_ask", "no_bid", "no_ask", "spot", "target", "model_p", "live", "book_age"]

    def __init__(self, base, data, feed=None):
        self.series, self.data = base["series"], data
        self.feed = feed
        self.momentum_weight = base.get("momentum_weight", 0.0)
        self.model_clamp = base.get("model_clamp", 0.02)
        self.tick_seconds = base.get("tick_seconds", 1)
        self.last_row = {}   # ticker -> epoch of last saved row
        self.live = {}   # ticker -> {"model_p", "mids": deque[(epoch, yes mid)], "jump_z", ...}
        self.coin_z = {}  # coin -> latest jump z
        self.dir = os.path.join(base["data_dir"], "prices")
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, f"prices_{now_utc():%Y%m%dT%H%M%SZ}.csv.gz")
        self.results_path = os.path.join(self.dir, "results.csv")
        self.done = set()
        self.results = {}   # (series, close epoch) -> yes/no, for the streak strategy
        self.found = []     # results looked up in the background, saved by tick()
        if os.path.exists(self.results_path):
            with open(self.results_path) as f:
                for r in csv.DictReader(f):
                    self.done.add(r["ticker"])
                    self.results[(r["series"], parse_time(r["close_time"]).timestamp())] = r["result"]
        else:
            with open(self.results_path, "w", newline="") as f:
                csv.writer(f).writerow(["ticker", "series", "close_time", "result"])
        self.buf, self.header_written = [], False
        self.pending, self.last_poll, self.last_flush = {}, {}, time.time()

    def save_result(self, ticker, series, close_s, res):
        if ticker in self.done:
            return
        with open(self.results_path, "a", newline="") as f:
            csv.writer(f).writerow([ticker, series, close_s, res])
        self.done.add(ticker)
        self.results[(series, parse_time(close_s).timestamp())] = res

    def catch_up(self, times=(0, 60, 180)):
        """Results of markets that finished between two runs (streaks need every one).
        Runs in the background; tick() saves what it finds."""
        source = getattr(self.data, "inner", self.data)

        def look():
            for wait in times:
                time.sleep(wait)
                for series in self.series:
                    try:
                        self.found += [(t, series, c, r) for t, c, r in source.recent_results(series)]
                    except Exception as e:
                        say(f"could not look up recent results for {series}: {e}")
        import threading
        threading.Thread(target=look, daemon=True).start()

    def tick(self):
        now = now_utc()
        while self.found:
            self.save_result(*self.found.pop())
        for series in self.series:
            for m in self.data.open_markets(series):
                close = parse_time(m.get("close_time"))
                if not close:
                    continue
                secs = (close - now).total_seconds()
                if 0 < secs <= 960:   # the current 15-min market
                    q = quote(m)
                    ep = now.timestamp()
                    spot = target = p = None
                    if self.feed:
                        coin = sig.coin_for(series)
                        spot = self.feed.get(coin, ep)
                        target = sig.target_price(m)
                        if spot is not None:
                            p = sig.model_prob_yes(self.feed.history(coin), target,
                                                   close.timestamp(), ep, self.momentum_weight,
                                                   self.model_clamp)
                    st = self.live.setdefault(m["ticker"], {"mids": deque(maxlen=1200)})
                    yb, ya = q.get("yes_bid"), q.get("yes_ask")
                    mid = (yb + ya) / 2 if yb is not None and ya is not None else (ya or yb)
                    st["mids"].append((ep, mid))
                    st["model_p"] = p
                    st["line_z"] = (sig.line_distance(self.feed.history(coin), target, close.timestamp(), ep)
                                    if spot is not None else None)
                    st["is_btc"] = series == "KXBTC15M"
                    st["market"] = (series, close.timestamp())
                    if self.feed and spot is not None:
                        z = sig.jump_z(self.feed.history(coin), ep)
                        st["jump_z"] = z
                        self.coin_z[coin] = z
                    if ep - self.last_row.get(m["ticker"], 0) < 0.95:
                        continue   # the file keeps 1 row per second; live state updates faster
                    self.last_row[m["ticker"]] = ep
                    self.buf.append([now.isoformat(timespec="seconds"), series, m["ticker"],
                                     m["close_time"], round(secs, 1), q["yes_bid"],
                                     q["yes_ask"], q["no_bid"], q["no_ask"],
                                     None if spot is None else round(spot, 2), target,
                                     None if p is None else round(p, 4),
                                     1 if m.get("_live") else 0, m.get("_book_age")])
                    if m["ticker"] not in self.done:
                        self.pending[m["ticker"]] = (series, m["close_time"], close)
        # look up results of markets that have closed
        for ticker, (series, close_s, close) in list(self.pending.items()):
            if (now - close).total_seconds() < 5 or time.time() - self.last_poll.get(ticker, 0) < 10:
                continue
            self.last_poll[ticker] = time.time()
            res = (self.data.market(ticker).get("result") or "").lower()
            if res in ("yes", "no"):
                self.save_result(ticker, series, close_s, res)
                del self.pending[ticker]
            elif (now - close).total_seconds() > 3600:
                del self.pending[ticker]   # give up after an hour
        if time.time() - self.last_flush >= 60:
            self.flush()

    def info(self, ticker):
        st = self.live.get(ticker)
        if not st:
            return {}
        now = now_utc().timestamp()
        mids = [(t, x) for t, x in st["mids"] if x is not None]
        then = [x for t, x in mids if t <= now - 5]
        series, close = st.get("market") or (None, 0)
        return {"model_p": st.get("model_p"),
                "prev_results": [self.results.get((series, close - 900 * k)) for k in range(1, 6)],
                "line_z": st.get("line_z"),
                "swing": sig.swing(st["mids"], now),
                "jump_z": st.get("jump_z"),
                "btc_jump_z": self.coin_z.get("BTC"),
                "is_btc": st.get("is_btc"),
                "mid_move5": (mids[-1][1] - then[-1]) if mids and then else None}

    def flush(self):
        self.last_flush = time.time()
        if len(self.live) > 50:   # forget old markets
            for t in list(self.live)[:-20]:
                del self.live[t]
                self.last_row.pop(t, None)
        if not self.buf:
            return
        with gzip.open(self.path, "at", newline="") as f:
            w = csv.writer(f)
            if not self.header_written:
                w.writerow(self.COLS)
                self.header_written = True
            w.writerows(self.buf)
        self.buf = []


def write_health(recorder, started_at, bots=()):
    """data/health.json: proof the run used live prices, for checking without the logs."""
    h = {"run_started": started_at, "run_ended": now_utc().isoformat(timespec="seconds")}
    if hasattr(recorder.data, "health"):
        h["kalshi"] = recorder.data.health()
    if getattr(recorder, "pace", None):
        h["reaction"] = recorder.pace.summary()
    h["strategy_waits_no_live_prices"] = sum(b.no_live for b in bots)
    feed = recorder.feed
    st = getattr(feed, "stream", None) if feed else None
    if st is not None:
        h["coinbase_stream"] = {"messages": st.messages, "connected_at_end": st.connected,
                                "connects": getattr(st, "connects", None)}
    if feed is not None:
        h["coin_price_failures"] = feed.errors
    path = os.path.join(os.path.dirname(recorder.dir), "health.json")
    with open(path, "w") as f:
        json.dump(h, f, indent=2)
    say("health: " + json.dumps(h))


MIN_TICK_GAP = 0.15   # never check more often than this, even when coins jump


class Pace:
    """How quickly the bot really reacted: time between checks and work per check."""
    def __init__(self):
        self.last, self.gaps, self.work, self.early = None, [], [], 0

    def tick(self, t):
        if self.last is not None:
            self.gaps.append(t - self.last)
        self.last = t

    def worked(self, secs):
        self.work.append(secs)

    def summary(self):
        def pct(xs, p):
            xs = sorted(xs)
            return round(1000 * xs[min(len(xs) - 1, int(len(xs) * p))]) if xs else None
        return {"checks": len(self.work), "ms_between_checks_typical": pct(self.gaps, 0.5),
                "ms_between_checks_p99": pct(self.gaps, 0.99), "ms_between_checks_worst": pct(self.gaps, 1),
                "ms_work_typical": pct(self.work, 0.5), "ms_work_p99": pct(self.work, 0.99),
                "checks_started_early_by_coin_jump": self.early}


def run_all(bots, minutes=None, recorder=None):
    started_at = now_utc().isoformat(timespec="seconds")
    deadline = time.time() + minutes * 60 if minutes else None
    for b in bots:
        b.say(f"started | {b.cfg['description']} | balance ${b.acct.balance:.2f}")
    if recorder:
        say(f"recording prices every second to {os.path.relpath(recorder.path, HERE)}")
    # GitHub's "Cancel" sends SIGTERM: turn it into a normal stop so data + health get saved
    import signal

    def _stop(signum, frame):
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, _stop)
    except ValueError:
        pass
    errors = 0
    next_beat, last_reads, last_live = time.time() + 60, 0, 0
    checked = False
    stream = getattr(recorder.feed, "stream", None) if recorder else None
    pace = Pace()
    if recorder:
        recorder.pace = pace
    try:
        # keep going while any strategy can trade, or forever if we're recording prices
        while recorder or any(b.active() for b in bots):
            if deadline and time.time() >= deadline:
                say("Time limit reached, stopping (state saved).")
                break
            wait = 30
            started = time.time()
            pace.tick(started)
            if stream is not None and hasattr(stream, "mark"):
                stream.mark()          # from here on, a coin jump starts the next check early
            try:
                if recorder:
                    if hasattr(recorder.data, "refresh"):
                        recorder.data.refresh(recorder.series)   # one batched request per tick
                    recorder.tick()
                    wait = recorder.tick_seconds
                for b in bots:
                    if b.active():
                        wait = min(wait, b.step())
                errors = 0
            except (ConnectionError, KeyError, ValueError) as e:
                errors += 1
                # one hiccup costs a fraction of a second, not 5; a long outage backs off to 30s
                wait = min(30, (1.0 if "429" in str(e) else 0.25) * 2 ** min(errors - 1, 7))
                say(f"ERROR ({errors} in a row): {e} -- no trading, retrying in {wait}s")
                for b in bots:
                    b.log.decision(action="ERROR", reason=str(e)[:200], balance=b.acct.balance)
            data = recorder.data if recorder else None
            if data is not None and hasattr(data, "health") and not checked and data.stats["ticks"] >= 3:
                checked = True
                h = data.health()
                for t, (ts, book) in list(data.books.items())[:3]:
                    q = book_quote(book)
                    say(f"order book check {t}: yes bid {q['yes_bid']} / no bid {q['no_bid']}")
                say(f"startup check: live prices {h['live_share']}, batch order books allowed: "
                    f"{h['batch_order_books_allowed']}, last problem: {h['last_error']}")
            if data is not None and hasattr(data, "health") and time.time() >= next_beat:
                st = data.stats
                reads, live = st["book_reads"] - last_reads, st["live_reads"] - last_live
                last_reads, last_live = st["book_reads"], st["live_reads"]
                stream = getattr(getattr(recorder.feed, "stream", None), "connected", None)
                say(f"status: live prices {100*live/max(1,reads):.0f}% of checks in the last minute, "
                    f"order-book errors so far {st['book_errors']}, "
                    f"strategies waiting for live prices {sum(b.no_live for b in bots)}, "
                    f"coin stream {'connected' if stream else 'NOT connected' if stream is False else 'off'}")
                next_beat = time.time() + 60
            if deadline:
                wait = min(wait, max(0, deadline - time.time()))
            # keep a steady pace: subtract the time this tick's work took
            pace.worked(time.time() - started)
            left = max(0.02, wait - (time.time() - started))
            if errors or stream is None or not hasattr(stream, "wait_for_jump"):
                time.sleep(left)
            else:
                gap = max(0.0, MIN_TICK_GAP - (time.time() - started))   # stay inside Kalshi's limits
                time.sleep(min(left, gap))
                if left > gap and stream.wait_for_jump(left - gap):
                    pace.early += 1
    except KeyboardInterrupt:
        say("Stopped (cancelled). Saving data and health report.")
    finally:
        if recorder:
            recorder.flush()
            try:
                write_health(recorder, started_at, bots)
            except Exception as e:
                say(f"could not write health report: {e}")
    compare(bots)


# ----------------------------------------------------------------------------
# Report
# ----------------------------------------------------------------------------

def report(acct, title="PAPER RESULTS"):
    s = acct.s
    t = s["trades"]
    print(f"\n================ {title} ================")
    print(f"Starting balance : ${s['starting_balance']:.2f}")
    print(f"Current cash     : ${s['balance']:.2f}  (+ {len(s['positions'])} open position(s))")
    if not t:
        print("No closed trades yet.")
        print("===============================================\n")
        return
    wins = [x for x in t if x["pnl"] > 0]
    total = sum(x["pnl"] for x in t)
    hows = {}
    for x in t:
        hows[x["exit_how"]] = hows.get(x["exit_how"], 0) + 1
    print(f"Closed trades    : {len(t)}")
    print(f"Wins             : {len(wins)}  ({100*len(wins)/len(t):.1f}%)")
    print("How they ended   : " + ", ".join(f"{k} {v}" for k, v in sorted(hows.items())))
    early = [x for x in t if not x["exit_how"].startswith("settled")]
    if early:
        print(f"Sold early       : {len(early)}, average sale {sum(x['exit_cents'] for x in early)/len(early):.1f}c")
    simple = sum(x.get("pnl_simple", x["pnl"]) for x in t)
    print(f"Total P&L        : ${total:+.2f}  ({100*total/s['starting_balance']:+.1f}%)  with real order-book fills")
    print(f"                   ${simple:+.2f}  ({100*simple/s['starting_balance']:+.1f}%)  with simple fills "
          f"(slippage cost ${simple - total:.2f})")
    print(f"Avg win / loss   : ${sum(x['pnl'] for x in wins)/max(1,len(wins)):+.2f} / "
          f"${sum(x['pnl'] for x in t if x['pnl']<=0)/max(1,len(t)-len(wins)):+.2f}")
    if s["halted"]:
        print(f"Status           : {s['halted']}")
    print("===============================================\n")


def compare(bots):
    for b in bots:
        report(b.acct, f"{b.name}: {b.cfg['description']}")
    print("\n=================================== COMPARISON ===================================")
    print("P&L real = filled through Kalshi's real order book.  P&L simple = every fill at the")
    print("best listed price.  slippage = how much real fills cost compared with simple ones.")
    print(f"{'strategy':<18}{'trades':>7}{'win %':>7}{'sold':>6}{'P&L real':>11}{'P&L simple':>12}{'slippage':>10}{'balance':>10}")
    for b in bots:
        t = b.acct.s["trades"]
        wins = sum(1 for x in t if x["pnl"] > 0)
        stops = sum(1 for x in t if not x["exit_how"].startswith("settled"))
        pnl = sum(x["pnl"] for x in t)
        psimple = sum(x.get("pnl_simple", x["pnl"]) for x in t)
        wr = f"{100*wins/len(t):.0f}%" if t else "-"
        print(f"{b.name:<18}{len(t):>7}{wr:>7}{stops:>6}{pnl:>+11.2f}{psimple:>+12.2f}"
              f"{psimple - pnl:>10.2f}{b.acct.balance:>10.2f}")
    print("==================================================================================\n")


def main():
    ap = argparse.ArgumentParser(description="Kalshi 15-min paper trading bot")
    ap.add_argument("--minutes", type=float, help="stop after this many minutes")
    ap.add_argument("--report", action="store_true", help="print results and exit")
    ap.add_argument("--reset", action="store_true", help="delete all paper accounts + logs")
    ap.add_argument("--resume", action="store_true", help="clear pauses/halts and continue")
    ap.add_argument("--config", help="path to config.json")
    a = ap.parse_args()

    base = load_config(a.config)
    cfgs = build_strategies(base)
    if a.reset:
        for c in cfgs:
            for name in ("paper_state.json", "decisions.csv", "trades.csv"):
                p = os.path.join(c["data_dir"], name)
                if os.path.exists(p):
                    os.remove(p)
        print("All paper accounts reset.")
        return
    data = CachedData(KalshiData(base["api_base_urls"]), background=True)
    stream = None
    if base.get("price_stream", True):
        stream = sig.CoinbaseStream([sig.coin_for(x) for x in base["series"]])
    recorder = PriceRecorder(base, data, sig.SpotFeed(stream=stream))
    bots = [Bot(c, data=data, state=recorder) for c in cfgs]
    if not a.report:
        recorder.catch_up()
    if a.report:
        compare(bots)
        return
    if a.resume:
        for b in bots:
            b.acct.s["halted"] = None
            b.acct.s["consecutive_losses"] = 0
            b.acct.save()
        print("Halts cleared.")
    run_all(bots, minutes=a.minutes, recorder=recorder)


if __name__ == "__main__":
    main()
