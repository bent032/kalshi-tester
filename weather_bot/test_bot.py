import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

import bot as B

CFG = json.load(open(os.path.join(B.HERE, "config.json")))
NBP = """ KNYC    NBM  NBP GUIDANCE    12/25/2026  1900 UTC
    SAT 26| SUN 27| MON 28|
 UTC    12| 00  12| 00  12| 00
 FHR    17| 29  41| 53  65| 77
 TXNMN  34| 44  36| 48  44| 49
 TXNSD   2|  2   1|  2   3|  5
 TXNP1  32| 42  35| 45  41| 43
"""
CLI = """CLINYC
...THE CENTRAL PARK NY CLIMATE SUMMARY FOR DECEMBER 26 2026...
VALID AS OF 0400 PM LOCAL TIME.
WEATHER ITEM   OBSERVED TIME   RECORD YEAR NORMAL
TEMPERATURE (F)
 TODAY
  MAXIMUM         45   1:52 PM  63    2015  40
  MINIMUM         33   6:01 AM   5    1980  30
"""


def mk(kind, lo, hi, ask, size="500.00", n=0):
    return {"ticker": f"KXHIGHNY-26DEC26-X{n}", "strike_type": kind, "floor_strike": lo,
            "cap_strike": hi, "yes_ask_dollars": f"{ask / 100:.4f}", "yes_ask_size_fp": size,
            "yes_bid_dollars": "0.0100", "yes_sub_title": f"{lo}-{hi}"}


def markets(asks):
    ks = [("less", None, 40), ("between", 40, 41), ("between", 42, 43), ("between", 44, 45),
          ("between", 46, 47), ("greater", 47, None)]
    return [mk(*k, a, n=i) for i, (k, a) in enumerate(zip(ks, asks))]


class Fake:
    def __init__(self, ms, latest_c=6.0, ahead=41, cli=CLI):
        self.ms, self.latest, self.ahead, self.cli, self.result = ms, latest_c, ahead, cli, ""

    def raw(self, url, timeout=0):
        if "/19/" in url and "20261225" in url:
            return NBP.encode()
        raise ConnectionError("404")

    def kalshi(self, path, **q):
        if path == "/markets":
            return {"markets": self.ms if q["series_ticker"] == "KXHIGHNY" else []}
        if path.endswith("/orderbook"):
            m = next(m for m in self.ms if m["ticker"] in path)
            return {"orderbook_fp": {"no_dollars": [
                ["0.0100", "9999.00"], [f"{1 - float(m['yes_ask_dollars']):.4f}", m["yes_ask_size_fp"]]]}}
        return {"market": {"result": self.result, "expiration_value": "45"}}

    def json(self, url):
        if "/types/CLI" in url:
            return {"@graph": [{"id": "x", "issuanceTime": "2026-12-26T21:35:00+00:00"}]}
        if "/products/" in url:
            return {"productText": self.cli}
        if "/observations" in url:
            return {"features": [{"properties": {"temperature": {"value": v}}} for v in (self.latest, None)]}
        if "/points/" in url:
            return {"properties": {"forecastHourly": "hourly"}}
        return {"properties": {"periods": [
            {"temperature": self.ahead, "startTime": "2026-12-26T19:00:00-05:00", "endTime": "2026-12-26T20:00:00-05:00"},
            {"temperature": 70, "startTime": "2026-12-27T13:00:00-05:00", "endTime": "2026-12-27T14:00:00-05:00"}]}}


NIGHT = datetime(2026, 12, 26, 3, 0, tzinfo=timezone.utc)      # evening before
EVENING = datetime(2026, 12, 26, 22, 0, tzinfo=timezone.utc)   # 5pm ET on the day


class Rules(unittest.TestCase):
    def test_strikes(self):
        self.assertTrue(B.wins(mk("between", 44, 45, 1), 45))
        self.assertFalse(B.wins(mk("between", 44, 45, 1), 46))
        self.assertFalse(B.wins(mk("greater", 47, None, 1), 47))
        self.assertFalse(B.wins(mk("less", None, 40, 1), 40))

    def test_chances_cover_everything(self):
        c = B.temp_chances(44, 2, CFG["strategies"]["forecast"])
        self.assertAlmostEqual(sum(B.chance(m, c) for m in markets([1] * 6)), 1, places=6)

    def test_parsers(self):
        self.assertEqual(B.event_date("KXHIGHNY-26DEC26-B45.5"), date(2026, 12, 26))
        self.assertEqual(B.event_date("KXHIGHNY-26DEC26-T47"), date(2026, 12, 26))
        self.assertEqual(B.parse_nbp(NBP, ["KNYC"])["KNYC"],
                         {date(2026, 12, 26): (44, 2), date(2026, 12, 27): (48, 2), date(2026, 12, 28): (49, 5)})
        self.assertEqual(B.parse_cli(CLI), (date(2026, 12, 26), 45))
        self.assertIsNone(B.parse_cli(CLI.replace("  45 ", "  MM ")))

    def test_fee_and_size(self):
        self.assertEqual(B.fee(100, 50, .07), 1.75)
        book = {"orderbook_fp": {"no_dollars": [["0.5000", "80.00"], ["0.6000", "100.00"], ["0.1000", "900"]]}}
        offers = B.yes_offers(book)
        self.assertEqual(offers[0], (40, 100))
        self.assertEqual(B.fill(offers, 60, 55), (140, round((100 * 40 + 40 * 50) / 140, 4)))
        self.assertEqual(B.fill(offers, 1000, 55)[0], 180)    # never pays more than the limit
        self.assertEqual(B.fill(offers, 1000, 30), (0, None))
        self.assertEqual(B.highest_worthwhile(.5, CFG["strategies"]["forecast"], .07), 38)


class Trading(unittest.TestCase):
    def bot(self, fake):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        return B.Bot(CFG, self.tmp.name, fake)

    def test_forecast_buys_best_range_once_and_settles(self):
        f = Fake(markets([5, 10, 25, 20, 30, 10]))
        b = self.bot(f)
        b.step(NIGHT)
        b.step(NIGHT + timedelta(minutes=5))
        a = b.acct["forecast"]
        self.assertEqual([p["range"] for p in a.s["open"]], ["44-45"])
        self.assertEqual(a.s["open"][0]["contracts"], 500)
        self.assertEqual(b.errors, {})
        f.result = "yes"
        b.step(NIGHT + timedelta(days=2))
        self.assertEqual(a.s["trades"][0]["pnl"], 500 - 100 - B.fee(500, 20, .07))
        self.assertEqual(a.balance, 1000 + a.s["trades"][0]["pnl"])
        again = B.Account(os.path.join(b.dir, "forecast"), 1000)   # survives a restart
        self.assertEqual(again.balance, a.balance)

    def test_forecast_skips_fair_prices_and_late_entries(self):
        b = self.bot(Fake(markets([5, 12, 25, 35, 25, 12])))
        b.step(NIGHT)
        self.assertEqual(b.acct["forecast"].bets(), 0)
        b = self.bot(Fake(markets([5, 10, 25, 20, 30, 10]), ahead=50))
        b.step(EVENING)
        self.assertEqual(b.acct["forecast"].bets(), 0)

    def test_late_day(self):
        cheap = [1, 1, 5, 80, 15, 1]
        for kw, bets in (({}, 1), ({"ahead": 44}, 0), ({"latest_c": 9.0}, 0),
                         ({"cli": CLI.replace("26 2026", "25 2026")}, 0)):
            b = self.bot(Fake(markets(cheap), **kw))
            b.step(EVENING)
            self.assertEqual(b.acct["late_day"].bets(), bets, kw)
        b = self.bot(Fake(markets([1, 1, 1, 99, 2, 1])))
        b.step(EVENING)
        self.assertEqual(b.acct["late_day"].bets(), 0)

    def test_skips_when_too_little_is_offered(self):
        ms = markets([5, 10, 25, 20, 30, 10])
        for m in ms:
            m["yes_ask_size_fp"] = "3.00"
        b = self.bot(Fake(ms))
        b.step(NIGHT)
        self.assertEqual(b.acct["forecast"].bets(), 0)

    def test_stops_at_100_and_one_bad_city_is_skipped(self):
        b = self.bot(Fake(markets([5, 10, 25, 20, 30, 10])))
        b.acct["forecast"].s["trades"] = [{"ticker": "OLD-1", "pnl": 0}] * 100
        b.step(NIGHT)
        self.assertEqual(len(b.acct["forecast"].s["open"]), 0)
        b = self.bot(Fake([{"ticker": "KXHIGHNY-26DEC26-X1"}]))
        b.step(NIGHT)
        self.assertIn("New York", b.errors)


if __name__ == "__main__":
    unittest.main()
