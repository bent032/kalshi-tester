import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

import bot as B

CFG = json.load(open(os.path.join(B.HERE, "config.json")))
CFG["run"] = ["forecast", "late_day"]
CFG["stop_after_trades"] = 100
NBP = """ KNYC    NBM  NBP GUIDANCE    12/25/2026  1900 UTC
    SAT 26| SUN 27| MON 28|
 UTC    12| 00  12| 00  12| 00
 FHR    17| 29  41| 53  65| 77
 TXNMN  34| 44  36| 48  44| 49
 TXNSD   2|  2   1|  2   3|  5
 TXNP1  32| 42  35| 45  41| 43
"""
NBS = """ KNYC    NBM  NBS GUIDANCE    12/26/2026  0700 UTC
 DT /DEC  26                /DEC  27
 UTC  12 15 18 21 00 03 06 09 12
 FHR  05 08 11 14 17 20 23 26 29
 TXN              52          36
 XND               2           1
 TMP  40 48 50 51 49 48 47 40 36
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
    strikes = {k: v for k, v in (("floor_strike", lo), ("cap_strike", hi)) if v is not None}   # as Kalshi sends them
    return {"ticker": f"KXHIGHNY-26DEC26-X{n}", "strike_type": kind, **strikes, "yes_ask_dollars": f"{ask / 100:.4f}", "yes_ask_size_fp": size,
            "yes_bid_dollars": "0.0100", "yes_sub_title": f"{lo}-{hi}"}


def markets(asks):
    ks = [("less", None, 40), ("between", 40, 41), ("between", 42, 43), ("between", 44, 45),
          ("between", 46, 47), ("greater", 47, None)]
    return [mk(*k, a, n=i) for i, (k, a) in enumerate(zip(ks, asks))]


class Fake:
    trades, low, candle = [], None, None

    def __init__(self, ms, latest_c=6.0, ahead=41, cli=CLI):
        self.ms, self.latest, self.ahead, self.cli, self.result = ms, latest_c, ahead, cli, ""

    nbs, morning = NBS, False

    def raw(self, url, timeout=0):
        if "nbstx" in url:
            return self.nbs.encode()
        if self.morning and "/07/" in url and "20261226" in url:
            return NBP.replace("12/25/2026  1900", "12/26/2026  0700").encode()
        if "/19/" in url and "20261225" in url:
            return NBP.encode()
        raise ConnectionError("404")

    def kalshi(self, path, **q):
        if path.endswith("/candlesticks"):
            return {"candlesticks": [dict(self.candle, end_period_ts=q["end_ts"])] if self.candle else []}
        if path == "/markets/trades":
            return {"trades": self.trades}
        if path == "/markets":
            return {"markets": self.ms if q["series_ticker"] in ("KXHIGHNY", self.low) else []}
        if path.endswith("/orderbook"):
            m = next(m for m in self.ms if m["ticker"] in path)
            return {"orderbook_fp": {"yes_dollars": [[m["yes_bid_dollars"], "5000.00"]], "no_dollars": [
                ["0.0100", "9999.00"], [f"{1 - float(m['yes_ask_dollars']):.4f}", m["yes_ask_size_fp"]]]}}
        return {"market": {"result": self.result, "expiration_value": "45"}}

    def json(self, url):
        if "/types/CLI" in url:
            return {"@graph": [{"id": "x", "issuanceTime": "2026-12-26T21:35:00+00:00"}]}
        if "/products/" in url:
            return {"productText": self.cli}
        if "/observations" in url:
            return {"features": [{"properties": {"temperature": {"value": v}, "timestamp": ts, "rawMessage": raw}}
                                 for v, ts, raw in ((self.latest, "2026-12-26T21:51:00+00:00", "RMK AO2 T00331010"),
                                                    (None, "2026-12-26T18:51:00+00:00", "RMK AO2 T00721010"))]}
        if "/points/" in url:
            return {"properties": {"forecastHourly": "hourly"}}
        return {"properties": {"periods": [
            {"temperature": self.ahead, "startTime": "2026-12-26T19:00:00-05:00", "endTime": "2026-12-26T20:00:00-05:00"},
            {"temperature": 70, "startTime": "2026-12-27T13:00:00-05:00", "endTime": "2026-12-27T14:00:00-05:00"}]}}


NIGHT = datetime(2026, 12, 26, 3, 0, tzinfo=timezone.utc)      # evening before
NINE = datetime(2026, 12, 26, 14, 0, tzinfo=timezone.utc)      # 9am ET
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

    def test_six_hour_max_that_starts_before_midnight_is_ignored(self):
        mid = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
        obs = lambda ts, raw: {"properties": {"timestamp": ts, "rawMessage": raw}}
        d = B.read_day([obs("2026-12-26T11:53:00+00:00", "RMK AO2 T01561100 10200 20150"),
                        obs("2026-12-26T17:53:00+00:00", "RMK AO2 T01670100 10172 20139")],
                       mid, datetime(2026, 12, 26, 18, 0, tzinfo=timezone.utc))
        self.assertEqual((d["top"], d["low"], d["now_temp"]), (63, 57, 62))

    def test_fee_and_size(self):
        self.assertEqual(B.fee(100, 50, .07), 1.75)
        book = {"orderbook_fp": {"no_dollars": [["0.5000", "80.00"], ["0.6000", "100.00"], ["0.1000", "900"]]}}
        offers = B.offers(book, "yes")
        self.assertEqual(offers[0], (40, 100))
        self.assertEqual(B.fill(offers, 60, 55), (140, round((100 * 40 + 40 * 50) / 140, 4)))
        self.assertEqual(B.fill(offers, 1000, 55)[0], 180)    # never pays more than the limit
        self.assertEqual(B.fill(offers, 1000, 30), (0, None))
        self.assertEqual(B.highest_worthwhile(.5, CFG["strategies"]["forecast"], .07), 38)


class Trading(unittest.TestCase):
    def bot(self, fake, run=None):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        return B.Bot(dict(CFG, run=run or CFG["run"]), self.tmp.name, fake)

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

    def test_no_side_pays_when_the_range_loses(self):
        f = Fake(markets([5, 10, 25, 20, 30, 10]))
        f.ms[2]["yes_bid_dollars"] = "0.2000"      # 42-43 can't win: the readings say 45F already
        b = self.bot(f, ["too_hot_already"])
        b.step(EVENING)
        a = b.acct["too_hot_already"]
        pos = a.s["open"][0]
        self.assertEqual((pos["range"], pos["side"], pos["ask"], pos["contracts"]), ("42-43", "no", 80, 125))
        f.result = "no"
        b.step(EVENING + timedelta(days=1))
        self.assertGreater(a.s["trades"][0]["pnl"], 0)

    def test_peak_passed_reads_the_station(self):
        b = self.bot(Fake(markets([1, 1, 5, 80, 15, 1])), ["peak_passed"])
        b.step(EVENING)
        self.assertEqual(b.acct["peak_passed"].s["open"][0]["range"], "44-45")

    def test_patient_order_waits_then_fills_at_its_price(self):
        f = Fake(markets([1, 1, 5, 60, 30, 1]))
        b = self.bot(f, ["patient_favorite"])
        a = b.acct["patient_favorite"]
        b.step(NIGHT)
        self.assertEqual((len(a.s["open"]), a.s["waiting"][0]["price"]), (0, 57))
        f.ms[3]["yes_ask_dollars"] = "0.5700"
        b.step(NIGHT + timedelta(hours=1))
        self.assertEqual((len(a.s["waiting"]), a.s["open"][0]["ask"], a.s["open"][0]["fee"]), (0, 57, 0))

    def test_patient_no_low(self):
        f = Fake(markets([1, 1, 9, 60, 30, 1]))
        f.low, f.ms[2]["yes_bid_dollars"] = "KXLOWTNYC", "0.0500"     # No: bid 91c, ask 95c
        f.morning = True
        b = self.bot(f, ["patient_no_low"])
        a, start = b.acct["patient_no_low"], datetime(2026, 12, 26, 14, 0, tzinfo=timezone.utc)   # 9am ET
        trade = lambda mins, price, n, side="yes": {
            "created_time": (start + timedelta(minutes=mins)).isoformat(), "taker_side": side,
            "yes_price_dollars": price, "count_fp": n}
        b.step(start)
        self.assertEqual({k: v["price"] for k, v in a.s["offers"].items()}, {"KXHIGHNY-26DEC26-X2": 92})
        self.assertEqual(a.s["open"], [])
        f.trades = [trade(1, "0.0700", "50.00"), trade(2, "0.0800", "30.00", "no"), trade(3, "0.0800", "40.00")]
        b.step(start + timedelta(minutes=5))
        self.assertEqual([(p["side"], p["contracts"], p["ask"], p["fee"]) for p in a.s["open"]], [("no", 40, 92, 0)])
        b.step(start + timedelta(minutes=10))          # the same trades must not count twice
        self.assertEqual(len(a.s["open"]), 1)
        f.trades = [trade(20, "0.0900", "5000.00")]
        b.step(start + timedelta(minutes=25))          # never more than 10% of the balance per city-day
        self.assertLessEqual(sum(p["cost"] for p in a.s["open"]), 100)
        self.assertGreater(sum(p["cost"] for p in a.s["open"]), 98)
        b.step(start + timedelta(hours=4, minutes=5))
        self.assertEqual(a.s["offers"], {})

    def test_patient_no_low_stays_out_when_the_evening_could_get_cold(self):
        f = Fake(markets([1, 1, 9, 60, 30, 1]))
        f.low, f.ms[2]["yes_bid_dollars"], f.morning = "KXLOWTNYC", "0.0500", True
        f.nbs = NBS.replace("47 40 36", "46 40 36")       # 46F by 1am is within 3F of the 42-43 range
        b = self.bot(f, ["patient_no_low"])
        b.step(datetime(2026, 12, 26, 14, 0, tzinfo=timezone.utc))
        self.assertEqual(b.acct["patient_no_low"].s["offers"], {})
        self.assertEqual(b.errors, {})

    def low_day(self, bid, ask, run, nbs=NBS, before=None):
        """Range 42-43 on a daily-low market at 9am ET, with the given Yes prices."""
        f = Fake(markets([1, 1, 9, 60, 30, 1]))
        f.low, f.morning, f.nbs, f.candle = "KXLOWTNYC", True, nbs, before
        f.ms = [f.ms[2]]
        f.ms[0].update(yes_bid_dollars=bid, yes_ask_dollars=ask)
        b = self.bot(f, run)
        b.step(NINE)
        self.assertEqual(b.errors, {})
        return f, b, {n: {k[19:]: o["price"] for k, o in a.s["offers"].items()} for n, a in b.acct.items()}

    def test_patient_family_rules(self):
        family = list(B.PATIENT_LOW)
        same = {"yes_ask": {"close_dollars": "0.0800"}}
        wide = self.low_day("0.0400", "0.0800", family, before=same)[2]      # No: bid 92c, ask 96c
        self.assertEqual(wide, {**{n: {"": 93} for n in family}, "top_price_no": {}, "extra_safe_no": {}})
        warm = NBS.replace("48 50 51 49 48 47 40 36", "50 50 51 50 50 50 50 50")
        self.assertEqual(self.low_day("0.0400", "0.0800", family, warm, same)[2]["extra_safe_no"], {"": 93})
        narrow = self.low_day("0.0500", "0.0800", family, before=same)[2]
        self.assertEqual((narrow["wide_gap_no"], narrow["patient_no_low"]), ({}, {"": 93}))
        for before in ({"yes_ask": {"close_dollars": "0.1000"}}, {"yes_ask": {"close_dollars": "1.0000"}}, None):
            self.assertEqual(self.low_day("0.0400", "0.0800", family, before=before)[2]["calm_no"], {})
        self.assertEqual(self.low_day("0.0100", "0.0300", family)[2]["top_price_no"], {"": 98})

    def test_both_sides_low_buys_yes(self):
        f, b, offers = self.low_day("0.9300", "0.9600", ["patient_no_low", "both_sides_low"])
        self.assertEqual(offers, {"patient_no_low": {}, "both_sides_low": {" yes": 94}})
        f.trades = [{"created_time": (NINE + timedelta(minutes=1)).isoformat(), "taker_side": side,
                     "yes_price_dollars": price, "count_fp": "20.00"}
                    for side, price in (("yes", "0.9400"), ("no", "0.9500"), ("no", "0.9400"))]
        b.step(NINE + timedelta(minutes=5))
        a = b.acct["both_sides_low"]
        self.assertEqual([(p["side"], p["contracts"], p["ask"]) for p in a.s["open"]], [("yes", 20, 94)])
        f.result = "yes"
        b.step(NINE + timedelta(days=1))
        self.assertEqual((a.s["trades"][0]["pnl"], b.acct["patient_no_low"].balance), (1.2, 1000))
        cold = self.low_day("0.9300", "0.9600", ["both_sides_low"], NBS.replace("47 40 36", "44 40 36"))[2]
        self.assertEqual(cold, {"both_sides_low": {}})       # 44F is within 3F of falling below 42

    def test_stops_after_the_last_day_but_still_settles(self):
        f = Fake(markets([1, 1, 9, 60, 30, 1]))
        f.low, f.ms[2]["yes_bid_dollars"], f.morning = "KXLOWTNYC", "0.0500", True
        for last_day, offers in (("2026-12-26", 1), ("2026-12-25", 0)):
            b = self.bot(f, ["patient_no_low"])
            b.cfg["last_day"] = last_day
            b.step(NINE)
            self.assertEqual(len(b.acct["patient_no_low"].s["offers"]), offers)
        b.cfg["cities"] = {"New York": CFG["cities"]["New York"]}
        self.assertTrue(b.finished(NINE))
        b.acct["patient_no_low"].buy("New York", f.ms[2], "no", 5, 92, 0, "", NINE)
        self.assertFalse(b.finished(NINE))
        f.result = "no"
        b.step(NINE + timedelta(days=1))
        self.assertTrue(b.finished(NINE + timedelta(days=1)))
        self.assertEqual(b.acct["patient_no_low"].balance, 1000.4)

    def test_every_strat_runs_on_a_normal_pass(self):
        b = self.bot(Fake(markets([5, 10, 25, 40, 30, 10])), list(B.STRATS) + ["forecast", "late_day"])
        for t in (NIGHT, NIGHT + timedelta(hours=12), EVENING):
            b.step(t)
            self.assertEqual(b.errors, {})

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
