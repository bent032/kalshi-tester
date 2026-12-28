import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import bot

with open(os.path.join(bot.HERE, "config.json")) as f:
    CFG = json.load(f)
LIVE_STAKES = {n: s.pop("stake_fraction", CFG["stake_fraction"]) for n, s in CFG["strategies"].items()}
UTC = timezone.utc
CLOSE = datetime(2026, 12, 27, 22, tzinfo=UTC)      # 5pm New York


def market(strike, bid, ask, volume=0, event="KXBTCD-26DEC2717"):
    return {"ticker": f"{event}-T{strike}", "status": "active", "yes_sub_title": f"${strike} or above",
            "yes_bid_dollars": str(bid / 100), "yes_ask_dollars": str(ask / 100), "volume_fp": str(volume), "floor_strike": strike}


class FakeKalshi:
    def __init__(self, markets, size=5000):
        self.markets, self.size, self.trades, self.results = markets, size, [], {}
        self.candles = {}

    def __call__(self, path, **q):
        if path == "/markets":
            return {"markets": [m for m in self.markets if m["ticker"].startswith(q["event_ticker"] + "-")]}
        if path == "/markets/trades":
            return {"trades": [t for t in self.trades if t["ticker"] == q["ticker"]]}
        if path == "/markets/candlesticks":
            return {"markets": [{"market_ticker": k, "candlesticks": v} for k, v in self.candles.items()]}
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
    def test_bet_sizes(self):
        self.assertEqual({n: f for n, f in LIVE_STAKES.items() if f != 0.2}, {"hour_hot": 0.1, "hour_safe": 0.1})
        b = make(["day_favorite"], FakeKalshi([market(1, 83, 85)]))
        b.cfg["strategies"] = {"day_favorite": dict(CFG["strategies"]["day_favorite"], stake_fraction=0.2)}
        b.step(CLOSE - timedelta(minutes=200))
        self.assertEqual(b.acct["day_favorite"].s["open"][0]["contracts"], 235)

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


class ThirtyDays(unittest.TestCase):
    def test_no_trade_limit_and_no_bets_after_the_end(self):
        self.assertIsNone(CFG["stop_after_trades"])
        api = FakeKalshi([market(1, 83, 85)])
        b = make(["day_favorite"], api)
        now = CLOSE - timedelta(minutes=200)
        b.cfg["last_bet_before"] = now.isoformat()
        b.step(now)
        self.assertEqual(b.acct["day_favorite"].bets(), 0)
        self.assertTrue(b.finished(now))
        b.step(now - timedelta(minutes=1))
        self.assertEqual(b.acct["day_favorite"].bets(), 1)
        self.assertFalse(b.finished(CLOSE))                       # still has to settle
        api.results[api.markets[0]["ticker"]] = "yes"
        b.step(CLOSE + timedelta(minutes=2))
        self.assertTrue(b.finished(CLOSE + timedelta(minutes=2)))


class HotBitcoin(unittest.TestCase):
    calm = [50000 + 10 * (i % 2) for i in range(300)]
    hot = calm[:-15] + [50000 + 100 * (i % 2) for i in range(15)]

    def test_is_hot(self):
        self.assertTrue(bot.btc_mood(self.hot, "hot"))
        self.assertFalse(bot.btc_mood(self.calm, "hot"))
        self.assertFalse(bot.btc_mood(self.hot[-100:], "hot"))    # not enough history to tell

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


class ExtraConditions(unittest.TestCase):
    now = CLOSE - timedelta(minutes=240)

    def run_one(self, strat, markets, history=(), btc=None):
        """history: {minutes ago: (yes bid, yes ask)} for the first market."""
        api = FakeKalshi(markets)
        api.candles = {markets[0]["ticker"]: [
            {"end_period_ts": int(self.now.timestamp()) - 60 * ago, "yes_bid": {"close_dollars": str(b / 100)},
             "yes_ask": {"close_dollars": str(a / 100)}} for ago, (b, a) in dict(history).items()]}
        b = bot.Bot(dict(CFG, run=[strat]), tempfile.mkdtemp(), api, lambda: btc)
        b.step(self.now)
        return b, api

    def bets(self, *a, **k):
        return self.run_one(*a, **k)[0].acct[a[0]].bets()

    def test_dip_needs_a_drop_from_an_hour_ago(self):
        self.assertEqual(self.bets("day_dip", [market(1, 80, 82)], {60: (90, 92)}), 1)
        self.assertEqual(self.bets("day_dip", [market(1, 80, 82)], {60: (85, 87)}), 0)
        self.assertEqual(self.bets("day_dip", [market(1, 80, 82)], {59: (90, 92)}), 0)
        self.assertEqual(self.bets("day_dip", [market(1, 18, 20)], {60: (8, 10)}), 1)       # the No side

    def test_steady_needs_two_hours_above_the_floor(self):
        flat = {5 * k: (88, 89) for k in range(1, 25)}
        self.assertEqual(self.bets("day_steady", [market(1, 88, 89)], flat), 1)
        self.assertEqual(self.bets("day_steady", [market(1, 88, 89)], {**flat, 60: (70, 72)}), 0)
        self.assertEqual(self.bets("day_steady", [market(1, 88, 89)], {k: v for k, v in flat.items() if k < 100}), 0)

    def test_far_and_calm(self):
        flat = [50000 + 10 * (i % 2) for i in range(300)]
        self.assertEqual(self.bets("day_far", [market(49000, 84, 86)], btc=flat), 1)
        self.assertEqual(self.bets("day_far", [market(49800, 84, 86)], btc=flat), 0)
        self.assertEqual(self.bets("day_far", [market(51000, 14, 16)], btc=flat), 1)         # the No side
        jumpy = [50000 + 100 * (i % 2) for i in range(240)]
        self.assertEqual(self.bets("day_calm", [market(1, 84, 86)], btc=jumpy + flat[:60]), 1)
        self.assertEqual(self.bets("day_calm", [market(1, 84, 86)], btc=flat[:240] + jumpy[:60]), 0)

    def test_two_ways_buys_both_sides_and_counts_as_one_bet(self):
        ms = [market(48000, 84, 85), market(50000, 15, 17)]
        self.assertEqual(self.bets("day_two_ways", ms[:1]), 0)
        b, api = self.run_one("day_two_ways", ms)
        a = b.acct["day_two_ways"]
        self.assertEqual([(p["side"], p["price"], p["contracts"]) for p in a.s["open"]], [("yes", 85, 58), ("no", 85, 58)])
        self.assertEqual(a.bets(), 1)
        api.results[ms[0]["ticker"]] = "yes"
        b.step(CLOSE + timedelta(minutes=2))
        self.assertEqual(a.settled(), {})                      # the other half is still open
        api.results[ms[1]["ticker"]] = "yes"
        b.step(CLOSE + timedelta(minutes=3))
        self.assertLess(list(a.settled().values())[0], 0)
        self.assertIn("| 1 | 0 | 0 |", b.report())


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
