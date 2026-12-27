import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import bot

with open(os.path.join(bot.HERE, "config.json")) as f:
    CFG = json.load(f)
UTC = timezone.utc
CLOSE = datetime(2026, 12, 27, 22, tzinfo=UTC)      # 5pm New York


def market(strike, bid, ask, volume=0, event="KXBTCD-26DEC2717"):
    return {"ticker": f"{event}-T{strike}", "status": "active", "yes_sub_title": f"${strike} or above",
            "yes_bid_dollars": str(bid / 100), "yes_ask_dollars": str(ask / 100), "volume_fp": str(volume)}


class FakeKalshi:
    def __init__(self, markets, size=5000):
        self.markets, self.size, self.trades, self.results = markets, size, [], {}

    def __call__(self, path, **q):
        if path == "/markets":
            return {"markets": [m for m in self.markets if m["ticker"].startswith(q["event_ticker"] + "-")]}
        if path == "/markets/trades":
            return {"trades": [t for t in self.trades if t["ticker"] == q["ticker"]]}
        tk = path.split("/")[2]
        m = next(m for m in self.markets if m["ticker"] == tk)
        if path.endswith("/orderbook"):
            return {"orderbook_fp": {"yes_dollars": [[m["yes_bid_dollars"], str(self.size)]],
                                     "no_dollars": [[str(1 - float(m["yes_ask_dollars"])), str(self.size)]]}}
        return {"market": {"result": self.results.get(tk, ""), "expiration_value": "49000"}}


def make(strats, api):
    return bot.Bot(dict(CFG, run=strats), tempfile.mkdtemp(), api)


class Rules(unittest.TestCase):
    def test_tickers_use_new_york_time(self):
        self.assertEqual(bot.event_ticker(CLOSE), "KXBTCD-26DEC2717")
        self.assertEqual(bot.event_ticker(datetime(2026, 7, 1, 4, tzinfo=UTC)), "KXBTCD-26JUL0100")

    def test_five_pm_is_daily_only(self):
        self.assertEqual(bot.next_closes(CLOSE - timedelta(minutes=30)), {"daily": CLOSE})
        c = bot.next_closes(CLOSE)
        self.assertEqual(c["hourly"], CLOSE + timedelta(hours=1))
        self.assertEqual(c["daily"], CLOSE + timedelta(days=1))

    def test_no_side_prices(self):
        self.assertEqual(bot.quotes(market(1, 14, 16)), [("yes", 14, 16), ("no", 84, 86)])
        self.assertEqual(bot.quotes(market(1, 0, 1)), [])
        self.assertEqual(bot.quotes(market(1, 99, 100)), [])

    def test_fee_and_fill(self):
        self.assertEqual(bot.fee(100, 50, .07), 1.75)
        self.assertEqual(bot.fill([(85, 50), (86, 1000), (90, 1000)], 100, 86), (50 + 66, round((42.5 + 56.76) / 116 * 100, 4)))
        self.assertEqual(bot.fill([(90, 10)], 100, 86), (0, None))


class Buying(unittest.TestCase):
    def test_buys_busiest_favorite_once_then_settles(self):
        api = FakeKalshi([market(1, 83, 85, 10), market(2, 14, 16, 10), market(3, 50, 52, 10)])
        b = make(["day_favorite"], api)
        b.step(CLOSE - timedelta(minutes=361))
        self.assertEqual(b.acct["day_favorite"].bets(), 0)          # too early
        api.markets[1]["volume_fp"] = "500"
        b.step(CLOSE - timedelta(minutes=360))
        a = b.acct["day_favorite"]
        pos = a.s["open"][0]
        self.assertEqual((pos["ticker"], pos["side"], pos["price"]), (api.markets[1]["ticker"], "no", 86))
        self.assertEqual(pos["contracts"], 116)                      # 10% of $1,000 at 86c
        b.step(CLOSE - timedelta(minutes=359))
        self.assertEqual(a.bets(), 1)
        b.step(CLOSE + timedelta(minutes=1))                         # no result yet
        self.assertEqual(len(a.s["open"]), 1)
        api.results[pos["ticker"]] = "no"
        b.step(CLOSE + timedelta(minutes=2))
        self.assertAlmostEqual(a.balance, 1000 + 116 - 99.76 - pos["fee"], 2)
        again = bot.Bot(dict(CFG, run=["day_favorite"]), os.path.dirname(os.path.dirname(os.path.dirname(a.path))), api)
        self.assertEqual(again.acct["day_favorite"].balance, a.balance)

    def test_losing_bet(self):
        api = FakeKalshi([market(1, 83, 85)])
        b = make(["day_favorite"], api)
        b.step(CLOSE - timedelta(minutes=200))
        api.results[api.markets[0]["ticker"]] = "no"
        b.step(CLOSE + timedelta(minutes=2))
        self.assertLess(b.acct["day_favorite"].balance, 900.1)

    def test_skips_thin_book_and_wrong_time(self):
        b = make(["day_favorite"], FakeKalshi([market(1, 83, 85)], size=20))
        b.step(CLOSE - timedelta(minutes=200))
        self.assertEqual(b.acct["day_favorite"].bets(), 0)
        b = make(["day_favorite"], FakeKalshi([market(1, 83, 85)]))
        b.step(CLOSE - timedelta(minutes=59))
        self.assertEqual(b.acct["day_favorite"].bets(), 0)

    def test_hourly_strat_ignores_the_daily_market(self):
        hour = CLOSE + timedelta(hours=1)
        api = FakeKalshi([market(1, 95, 96), market(2, 95, 96, event=bot.event_ticker(hour))])
        b = make(["hour_safe"], api)
        b.step(CLOSE - timedelta(minutes=20))
        self.assertEqual(b.acct["hour_safe"].bets(), 0)
        b.step(hour - timedelta(minutes=20))
        self.assertEqual(b.acct["hour_safe"].bets(), 1)

    def test_stops_after_the_limit(self):
        b = make(["day_favorite"], FakeKalshi([market(1, 83, 85)]))
        b.cfg["stop_after_trades"] = 0
        b.step(CLOSE - timedelta(minutes=200))
        self.assertEqual(b.acct["day_favorite"].bets(), 0)


class HotBitcoin(unittest.TestCase):
    calm = [50000 + 10 * (i % 2) for i in range(300)]
    hot = calm[:-15] + [50000 + 100 * (i % 2) for i in range(15)]

    def test_is_hot(self):
        self.assertTrue(bot.is_hot(self.hot))
        self.assertFalse(bot.is_hot(self.calm))
        self.assertFalse(bot.is_hot(self.hot[-100:]))    # not enough history to tell

    def test_only_bets_when_hot(self):
        hour = CLOSE + timedelta(hours=1)
        for prices, bets in ((self.calm, 0), (self.hot, 1)):
            b = bot.Bot(dict(CFG, run=["hour_hot"]), tempfile.mkdtemp(),
                        FakeKalshi([market(1, 90, 91, event=bot.event_ticker(hour))]), lambda: prices)
            b.step(hour - timedelta(minutes=20))
            self.assertEqual(b.acct["hour_hot"].bets(), bets)

    def test_no_bitcoin_prices_means_no_bet(self):
        def down():
            raise ConnectionError("down")
        hour = CLOSE + timedelta(hours=1)
        b = bot.Bot(dict(CFG, run=["hour_hot"]), tempfile.mkdtemp(),
                    FakeKalshi([market(1, 90, 91, event=bot.event_ticker(hour))]), down)
        b.step(hour - timedelta(minutes=20))
        self.assertEqual(b.acct["hour_hot"].bets(), 0)


class Posting(unittest.TestCase):
    def setUp(self):
        self.api = FakeKalshi([market(1, 83, 86, 10)])
        self.b = make(["day_favorite_patient"], self.api)
        self.a = self.b.acct["day_favorite_patient"]
        self.t = CLOSE - timedelta(minutes=300)
        self.b.step(self.t)

    def trade(self, price):
        self.api.trades = [{"ticker": self.api.markets[0]["ticker"], "yes_price_dollars": str(price / 100)}]
        self.api.markets[0]["volume_fp"] = "60"
        self.b.step(self.t + timedelta(minutes=1))

    def test_trade_at_our_price_is_not_enough(self):
        self.trade(83)
        self.assertEqual(self.a.bets(), 0)

    def test_trade_below_our_price_fills_with_no_fee(self):
        self.trade(82)
        pos = self.a.s["open"][0]
        self.assertEqual((pos["side"], pos["price"], pos["fee"], pos["contracts"]), ("yes", 83, 0, 120))

    def test_no_side(self):
        self.assertTrue(bot.traded_through([{"yes_price_dollars": "0.18"}], "no", 83))
        self.assertFalse(bot.traded_through([{"yes_price_dollars": "0.17"}], "no", 83))

    def test_old_offers_are_dropped(self):
        self.api.trades = [{"ticker": self.api.markets[0]["ticker"], "yes_price_dollars": "0.5"}]
        self.b.step(self.t + timedelta(minutes=10))
        self.assertEqual(self.a.bets(), 0)


if __name__ == "__main__":
    unittest.main()
