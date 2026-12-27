"""
Downloads Bitcoin, Ethereum and Solana prices for every second from Binance's public files.

  python coins.py --out DIR --from 2026-09-27 --to 2026-12-26

Writes coins/COIN/DAY.csv.gz with one price per line, the last price of each second of the UTC day
(86,400 lines, empty = no data). Binance trades against USDT, and Kalshi settles on a dollar index,
so prices sit a little apart: compare with the target and final average in markets/ to correct for it.
"""
import argparse
import gzip
import io
import os
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

URL = "https://data.binance.vision/data/spot/daily/klines/{0}USDT/1s/{0}USDT-1s-{1}.zip"


def one(job):
    out, coin, day = job
    path = os.path.join(out, "coins", coin, f"{day}.csv.gz")
    if os.path.exists(path):
        return f"{coin} {day}: already there"
    with urllib.request.urlopen(URL.format(coin, day), timeout=120) as r:
        z = zipfile.ZipFile(io.BytesIO(r.read()))
    start = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
    prices = [""] * 86400
    for line in z.read(z.namelist()[0]).decode().splitlines():
        c = line.split(",")
        if c[0].isdigit():
            t = int(c[0]) // (1_000_000 if len(c[0]) > 13 else 1000) - start      # files use micro- or milliseconds
            if 0 <= t < 86400:
                prices[t] = f"{float(c[4]):g}" if float(c[4]) < 1000 else f"{float(c[4]):.2f}"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path + ".tmp", "wt") as f:
        f.write("\n".join(prices) + "\n")
    os.replace(path + ".tmp", path)
    return f"{coin} {day}: {sum(p != '' for p in prices)} seconds"


def main():
    ap = argparse.ArgumentParser(description="Download second-by-second coin prices")
    ap.add_argument("--out", required=True)
    ap.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    ap.add_argument("--to", dest="last", type=date.fromisoformat, required=True)
    a = ap.parse_args()
    days = [a.first + timedelta(days=k) for k in range((a.last - a.first).days + 1)]
    with ThreadPoolExecutor(8) as pool:
        for line in pool.map(one, [(a.out, c, d) for d in days for c in ("BTC", "ETH", "SOL")]):
            print(line, flush=True)


if __name__ == "__main__":
    main()
