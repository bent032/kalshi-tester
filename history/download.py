"""
Downloads Kalshi's past 15-minute Bitcoin, Ethereum and Solana markets (public data, no account).

  python download.py --out DIR --from 2026-09-27 --to 2026-12-26 --minutes 320

In this order, so the most useful data is there early (Bitcoin has by far the most trades, so it goes last):
  1. markets/DAY.csv.gz         every market: target, final average, result, volume
  2. last5/COIN/DAY.csv.gz      every trade in the last 5 minutes, summed up per second
  3. minutes/DAY.csv.gz         Kalshi's price once a minute (bid and ask: open, high, low, close)
  4. first10/COIN/DAY.csv.gz    every trade in the first 10 minutes

A file that exists is finished, so the script can be stopped and started again at any time.

Trade files, one row per market and second (prices are the Yes side, in cents):
  left     seconds until the market closes (0 to 1 = the last second)
  ask_*    trades where someone bought Yes: what buying Yes cost (first, high, low, last)
  bid_*    trades where someone bought No: what selling Yes paid. Buying No cost 100 minus this
  *_n      contracts traded
"""
import argparse
import csv
import gzip
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

API = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = ("KXBTC15M", "KXETH15M", "KXSOL15M")
NEW_YORK = ZoneInfo("America/New_York")
WORKERS = 6


class Stop(Exception):
    """Out of time: leave the current file unfinished."""


class Api:
    """GET with a shared pace that speeds up slowly and backs off when Kalshi says 429."""
    def __init__(self, deadline):
        self.gap, self.next, self.lock = 0.15, 0.0, threading.Lock()
        self.deadline, self.calls, self.limited = deadline, 0, 0

    def get(self, path, **params):
        url = API + path + ("?" + urllib.parse.urlencode(params, safe=",") if params else "")
        error = None
        for attempt in range(40):
            with self.lock:
                now = time.time()
                at = self.next = max(self.next + self.gap, now)
            if at > self.deadline:
                raise Stop
            time.sleep(max(0, at - now))
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "paper-bot/1.0"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read())
                with self.lock:
                    self.calls += 1
                    self.gap = max(0.05, self.gap * 0.995)
                return data
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return {}
                if e.code != 429 and e.code < 500:
                    raise RuntimeError(f"{url[:200]}: HTTP {e.code} {e.read()[:300]}")
                error = e
                with self.lock:
                    self.limited += 1
                    self.gap = min(1.0, self.gap * 1.1)
                    self.next = max(self.next, time.time() + 0.5)
            except (OSError, ValueError) as e:
                error = e
                time.sleep(min(10, 1 + attempt))
        raise RuntimeError(f"{url}: {error}")


def epoch(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def cents(x):
    return "" if x in (None, "") else f"{float(x) * 100:.4g}"


def write(path, header, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path + ".tmp", "wt", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    os.replace(path + ".tmp", path)


def read(path):
    with gzip.open(path, "rt", newline="") as f:
        return list(csv.DictReader(f))


def tickers_of(day):
    """The 288 possible tickers for one UTC day (names use New York time)."""
    out = []
    for k in range(1, 97):
        close = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(minutes=15 * k)
        t = close.astimezone(NEW_YORK)
        out += [f"{s}-{t:%y}{t:%b}".upper() + f"{t:%d%H%M}-{t:%M}" for s in SERIES]
    return out


def chunks(items, n):
    return [items[i:i + n] for i in range(0, len(items), n)]


def day_markets(api, pool, day):
    names = tickers_of(day)
    found = {}
    for path in ("/markets", "/historical/markets"):       # around the cutoff a day can be split over both
        left = [t for t in names if t not in found]
        for r in pool.map(lambda c: api.get(path, tickers=",".join(c), limit=100), chunks(left, 60)):
            for m in r.get("markets", []):
                if m.get("result") in ("yes", "no"):
                    found[m["ticker"]] = m
    return [found[t] for t in names if t in found]


def is_old(m, cutoff):
    return epoch(m.get("settlement_ts") or m["close_time"]) < cutoff


def span(markets):
    return dict(start_ts=int(min(epoch(m["open_time"]) for m in markets)),
                end_ts=int(max(epoch(m["close_time"]) for m in markets)))


def minute_batches(markets):
    """Kalshi allows 10,000 minutes a request, counted as markets x length of the whole time span."""
    out = []
    for m in sorted(markets, key=lambda m: m["open_time"]):
        if out:
            t = span(out[-1] + [m])
            if len(out[-1]) < 99 and (len(out[-1]) + 1) * ((t["end_ts"] - t["start_ts"]) / 60 + 1) <= 9000:
                out[-1].append(m)
                continue
        out.append([m])
    return out


def day_minutes(api, pool, markets, cutoff):
    """One row per market and minute. Old markets must be asked for one at a time."""
    new = [m for m in markets if not is_old(m, cutoff)]
    got = {}
    for r in pool.map(lambda c: api.get("/markets/candlesticks", market_tickers=",".join(m["ticker"] for m in c),
                                        **span(c), period_interval=1), minute_batches(new)):
        for x in r.get("markets", []):
            got[x["market_ticker"]] = x["candlesticks"]

    def one(m):
        r = api.get(f"/historical/markets/{m['ticker']}/candlesticks", start_ts=int(epoch(m["open_time"])),
                    end_ts=int(epoch(m["close_time"])), period_interval=1)
        return m["ticker"], r.get("candlesticks", [])
    got.update(pool.map(one, [m for m in markets if m["ticker"] not in got]))

    def pick(d, k):
        return cents(d.get(k + "_dollars", d.get(k)))
    rows = []
    for m in markets:
        close = epoch(m["close_time"])
        for c in got.get(m["ticker"], []):
            row = [m["ticker"], int(close - c["end_period_ts"])]
            for side in ("yes_bid", "yes_ask"):
                row += [pick(c.get(side) or {}, k) for k in ("open", "high", "low", "close")]
            rows.append(row + [c.get("volume_fp", c.get("volume"))])
    return rows


def market_trades(api, m, first, last, cutoff):
    """Every trade from `first` to `last` seconds before the close, as one row per second."""
    close, cursor, secs = epoch(m["close_time"]), None, {}
    path = "/historical/trades" if is_old(m, cutoff) else "/markets/trades"
    while True:
        params = dict(ticker=m["ticker"], limit=1000, min_ts=int(close - first), max_ts=int(close - last))
        if cursor:
            params["cursor"] = cursor
        r = api.get(path, **params)
        for t in r.get("trades", []):                      # newest first
            left = close - epoch(t["created_time"])
            if not last < left <= first:
                continue
            p, n = float(t["yes_price_dollars"]) * 100, float(t["count_fp"])
            sides = secs.setdefault(int(left), {})
            s = sides.setdefault(t["taker_side"], [p, p, p, p, 0.0])     # first, high, low, last, contracts
            s[0], s[1], s[2] = p, max(s[1], p), min(s[2], p)
            s[4] += n
        cursor = r.get("cursor")
        if not cursor or not r.get("trades"):
            break
    rows = []
    for left in sorted(secs, reverse=True):
        row = [m["ticker"], left]
        for side in ("yes", "no"):
            s = secs[left].get(side)
            row += [f"{x:.4g}" for x in s[:4]] + [f"{s[4]:.6g}"] if s else [""] * 5
        rows.append(row)
    return rows


MARKET_FIELDS = ["ticker", "series", "open_time", "close_time", "target", "final_average", "result", "contracts"]
MINUTE_FIELDS = ["ticker", "left"] + [f"{s}_{k}" for s in ("bid", "ask") for k in ("open", "high", "low", "close")] + ["contracts"]
TRADE_FIELDS = ["ticker", "left"] + [f"{s}_{k}" for s in ("ask", "bid") for k in ("first", "high", "low", "last", "n")]


def run(out, first_day, last_day, minutes, save=lambda note: None):
    """Returns True when everything is downloaded."""
    started = time.time()
    api = Api(started + minutes * 60)
    cutoff = epoch(api.get("/historical/cutoff")["market_settled_ts"])
    days = [last_day - timedelta(days=k) for k in range((last_day - first_day).days + 1)]
    path = lambda kind, day: os.path.join(out, kind, f"{day}.csv.gz")

    def note(text):
        print(f"[{(time.time() - started) / 60:5.0f} min] {text} | {api.calls} requests, "
              f"{api.limited} slowed down", flush=True)

    with ThreadPoolExecutor(WORKERS) as pool:
        try:
            for day in days:
                if os.path.exists(path("markets", day)):
                    continue
                ms = day_markets(api, pool, day)
                write(path("markets", day), MARKET_FIELDS, [
                    [m["ticker"], m["ticker"].split("-")[0], m["open_time"], m["close_time"], m.get("floor_strike"),
                     m.get("expiration_value"), m["result"], m.get("volume_fp", m.get("volume"))] for m in ms])
                note(f"{day}: {len(ms)} markets")
            save("markets")
            old_first = sorted(days, key=lambda d: (d >= date.fromtimestamp(cutoff), -d.toordinal()))
            for kind, first, last in (("last5", 300, 0), ("minutes", 0, 0), ("first10", 900, 300)):
                if kind == "minutes":
                    for day in days:
                        if not os.path.exists(path("minutes", day)):
                            rows = day_minutes(api, pool, read(path("markets", day)), cutoff)
                            write(path("minutes", day), MINUTE_FIELDS, rows)
                            note(f"minutes {day}: {len(rows)}")
                            save(f"minutes {day}")
                    continue
                jobs = [(s, d) for d in days for s in ("KXETH15M", "KXSOL15M")] + [("KXBTC15M", d) for d in old_first]
                for s, day in jobs:
                    p = path(f"{kind}/{s}", day)
                    if os.path.exists(p):
                        continue
                    ms = [m for m in read(path("markets", day)) if m["series"] == s]
                    rows = [r for part in pool.map(lambda m: market_trades(api, m, first, last, cutoff), ms) for r in part]
                    write(p, TRADE_FIELDS, rows)
                    note(f"{kind} {s} {day}: {len(rows)} seconds with trades")
                    save(f"{kind} {day}")
        except Stop:
            pool.shutdown(cancel_futures=True)
            note("out of time, the next run goes on from here")
            save("partial")
            return False
    note("everything is downloaded")
    save("complete")
    return True


def git_saver(out, every=600):
    """Commits and pushes at most every 10 minutes (and at the end)."""
    import subprocess
    last = [time.time()]

    def save(text):
        if text not in ("partial", "complete") and time.time() - last[0] < every:
            return
        last[0] = time.time()
        git = lambda *a: subprocess.run(["git", "-C", out, *a])
        git("add", "-A")
        git("commit", "-qm", f"history data: {text}")
        for _ in range(4):
            if git("push", "-q").returncode == 0:
                return
            git("pull", "-q", "--rebase")
            time.sleep(10)
        print("could not push; trying again later", flush=True)
    return save


def main():
    ap = argparse.ArgumentParser(description="Download Kalshi's past 15-minute crypto markets")
    ap.add_argument("--out", required=True)
    ap.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    ap.add_argument("--to", dest="last", type=date.fromisoformat, required=True)
    ap.add_argument("--minutes", type=float, default=320)
    ap.add_argument("--git-save", action="store_true")
    a = ap.parse_args()
    done = run(a.out, a.first, a.last, a.minutes, git_saver(a.out) if a.git_save else lambda n: None)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"done={'true' if done else 'false'}\n")


if __name__ == "__main__":
    main()
