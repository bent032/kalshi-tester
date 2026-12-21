"""Offline tests: run with  python -m unittest -v"""
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import bot


def make_cfg(tmp):
    with open(os.path.join(bot.HERE, "config.json")) as f:
        cfg = json.load(f)
    cfg["data_dir"] = tmp
    return cfg


class FakeData:
    """Pretend Kalshi: one market whose prices we control."""
    def __init__(self, close_time):
        self.m = {"ticker": "KXBTC15M-TEST", "close_time": close_time.isoformat().replace("+00:00", "Z"),
                  "status": "open", "result": "",
                  "yes_ask": 50, "yes_bid": 49, "no_ask": 51, "no_bid": 50}

    def set(self, yes_ask, yes_bid):
        self.m.update(yes_ask=yes_ask, yes_bid=yes_bid, no_ask=100 - yes_bid, no_bid=100 - yes_ask)

    def open_markets(self, series):
        return [dict(self.m)] if self.m["status"] == "open" else []

    def market(self, ticker):
        return dict(self.m)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class RuleTests(unittest.TestCase):
    cfg = {"entry_threshold_cents": 81, "max_entry_price_cents": 97.5}

    def test_entry_yes(self):
        self.assertEqual(bot.pick_entry({"yes_ask": 85, "no_ask": 17}, self.cfg)[0], "yes")

    def test_entry_no(self):
        self.assertEqual(bot.pick_entry({"yes_ask": 15, "no_ask": 88}, self.cfg)[0], "no")

    def test_entry_below_threshold(self):
        self.assertIsNone(bot.pick_entry({"yes_ask": 80, "no_ask": 22}, self.cfg)[0])

    def test_entry_above_cap(self):
        self.assertIsNone(bot.pick_entry({"yes_ask": 98, "no_ask": 3}, self.cfg)[0])

    def test_entry_both_sides(self):
        self.assertIsNone(bot.pick_entry({"yes_ask": 90, "no_ask": 90}, self.cfg)[0])

    def test_empty_book(self):
        self.assertIsNone(bot.pick_entry({"yes_ask": None, "no_ask": None}, self.cfg)[0])

    def test_stop_loss(self):
        self.assertTrue(bot.stop_loss_hit("yes", {"yes_bid": 64}, 65)[0])
        self.assertFalse(bot.stop_loss_hit("yes", {"yes_bid": 65}, 65)[0])
        self.assertTrue(bot.stop_loss_hit("no", {"no_bid": 60}, 65)[0])

    def test_sizing(self):
        # 10% of $1000 = $100 / $0.85 = 117 contracts
        self.assertEqual(bot.contracts_for(1000, 0.10, 85), 117)

    def test_fee(self):
        # 0.07 * 100 * 0.85 * 0.15 = 0.8925 -> $0.90
        self.assertEqual(bot.taker_fee(100, 85, 0.07), 0.90)

    def test_dollar_fields(self):
        q = bot.quote({"yes_ask_dollars": "0.8200", "yes_bid_dollars": "0.8100",
                       "no_ask_dollars": "0.1900", "no_bid_dollars": "0.1800"})
        self.assertEqual(q["yes_ask"], 82.0)
        self.assertEqual(q["no_bid"], 18.0)


class SimulationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = make_cfg(self.tmp)
        self.start = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
        self.close = self.start + timedelta(minutes=15)
        self.clock = Clock(self.start)
        self._orig = bot.now_utc
        bot.now_utc = self.clock
        self.data = FakeData(self.close)
        self.b = bot.Bot(self.cfg, data=self.data)

    def tearDown(self):
        bot.now_utc = self._orig
        shutil.rmtree(self.tmp)

    def at(self, secs_left):
        self.clock.t = self.close - timedelta(seconds=secs_left)

    def test_no_trade_before_window(self):
        self.data.set(90, 89)
        self.at(200)
        self.b.step()
        self.assertEqual(self.b.acct.s["positions"], [])

    def test_buy_then_win(self):
        self.at(170)
        self.data.set(70, 69)
        self.b.step()
        self.assertEqual(self.b.acct.s["positions"], [], "70c should not trigger")
        self.at(150)
        self.data.set(84, 83)
        self.b.step()
        pos = self.b.acct.s["positions"][0]
        self.assertEqual((pos["side"], pos["entry_cents"], pos["contracts"]), ("yes", 84, 119))
        # market closes and settles YES
        self.at(-5)
        self.data.m.update(status="settled", result="yes")
        self.b.step()
        t = self.b.acct.s["trades"][0]
        self.assertEqual(t["exit_how"], "settled_win")
        self.assertGreater(t["pnl"], 0)

    def test_stop_loss_sells(self):
        self.at(160)
        self.data.set(85, 84)
        self.b.step()
        self.assertEqual(len(self.b.acct.s["positions"]), 1)
        self.at(100)
        self.data.set(66, 64)   # yes bid 64 < 65
        self.b.step()
        t = self.b.acct.s["trades"][0]
        self.assertEqual((t["exit_how"], t["exit_cents"]), ("stop_loss", 64))
        self.assertLess(t["pnl"], 0)
        # one trade per market: no re-entry even if price comes back
        self.at(90)
        self.data.set(90, 89)
        self.b.step()
        self.assertEqual(self.b.acct.s["positions"], [])

    def test_buys_no_side(self):
        self.at(120)
        self.data.set(12, 11)   # no ask = 89
        self.b.step()
        self.assertEqual(self.b.acct.s["positions"][0]["side"], "no")

    def test_skip_after_cutoff(self):
        self.at(25)
        self.data.set(90, 89)
        self.b.step()
        self.assertEqual(self.b.acct.s["positions"], [])

    def test_pause_after_three_losses(self):
        self.b.cfg["max_consecutive_losses"] = 3
        self.b.acct.s["consecutive_losses"] = 3
        self.at(120)
        self.data.set(90, 89)
        self.b.step()
        self.assertEqual(self.b.acct.s["positions"], [])
        self.assertIn("paused", self.b.acct.s["halted"])

    def test_state_survives_restart(self):
        self.at(120)
        self.data.set(90, 89)
        self.b.step()
        b2 = bot.Bot(self.cfg, data=self.data)
        self.assertEqual(len(b2.acct.s["positions"]), 1)


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        base = make_cfg(self.tmp)
        self.cfgs = {c["name"]: c for c in bot.build_strategies(base)}
        self.start = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
        self.close = self.start + timedelta(minutes=15)
        self.clock = Clock(self.start)
        self._orig = bot.now_utc
        bot.now_utc = self.clock
        self.data = FakeData(self.close)
        self.bots = {n: bot.Bot(c, data=self.data) for n, c in self.cfgs.items()}

    def tearDown(self):
        bot.now_utc = self._orig
        shutil.rmtree(self.tmp)

    def at(self, secs_left):
        self.clock.t = self.close - timedelta(seconds=secs_left)

    def step_all(self):
        for b in self.bots.values():
            b.step()

    def test_four_strategies_with_own_folders(self):
        self.assertEqual(set(self.cfgs), {"baseline", "no_stop", "max_90", "last_90s", "last_90s_nostop"})
        self.assertEqual(len({c["data_dir"] for c in self.cfgs.values()}), 5)
        self.assertEqual(self.cfgs["baseline"]["max_entry_price_cents"], 95)
        self.assertEqual(self.cfgs["max_90"]["max_entry_price_cents"], 90)

    def test_same_market_different_choices(self):
        # 150s left, yes ask 93: baseline + no_stop buy; max_90 (cap) and last_90s (too early) don't
        self.at(150)
        self.data.set(93, 92)
        self.step_all()
        held = {n for n, b in self.bots.items() if b.acct.s["positions"]}
        self.assertEqual(held, {"baseline", "no_stop"})
        self.bots.pop("last_90s_nostop")
        # price crashes to 50: baseline stops out, no_stop keeps holding
        self.at(120)
        self.data.set(51, 50)
        self.step_all()
        self.assertEqual(self.bots["baseline"].acct.s["trades"][0]["exit_how"], "stop_loss")
        self.assertEqual(len(self.bots["no_stop"].acct.s["positions"]), 1)
        # market recovers and settles YES: no_stop wins
        self.at(-5)
        self.data.m.update(status="settled", result="yes")
        self.step_all()
        self.assertEqual(self.bots["no_stop"].acct.s["trades"][0]["exit_how"], "settled_win")


class RecorderAndBacktestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.base = make_cfg(self.tmp)
        self.start = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
        self.close = self.start + timedelta(minutes=15)
        self.clock = Clock(self.start)
        self._orig = bot.now_utc
        bot.now_utc = self.clock
        self.data = FakeData(self.close)

    def tearDown(self):
        bot.now_utc = self._orig
        shutil.rmtree(self.tmp)

    def test_record_then_backtest(self):
        import backtest
        self.base["series"] = ["KXBTC15M"]
        rec = bot.PriceRecorder(self.base, self.data)
        # 150s left: yes 90; 100s left: crash to yes bid 60; 60s left: recovers; settles YES
        path = [(170, 70, 69), (150, 90, 89), (120, 88, 87), (100, 61, 60), (60, 92, 91), (40, 97, 96)]
        for secs, ask, bid in path:
            self.clock.t = self.close - timedelta(seconds=secs)
            self.data.set(ask, bid)
            rec.tick()
        self.data.m.update(status="settled", result="yes")
        self.clock.t = self.close + timedelta(seconds=30)
        rec.tick()
        rec.flush()
        markets = backtest.load(rec.dir)
        self.assertEqual(len(markets), 1)
        rows, result = markets["KXBTC15M-TEST"]
        self.assertEqual((len(rows), result), (6, "yes"))
        stop70 = backtest.simulate(rows, result, {"stop": 70, "window": 180, "cap": 95, "entry": 81})
        self.assertEqual((stop70["entry"], stop70["how"], stop70["exit"]), (90, "stop_loss", 60))
        nostop = backtest.simulate(rows, result, {"stop": None, "window": 180, "cap": 95, "entry": 81})
        self.assertEqual(nostop["how"], "settled_win")
        late = backtest.simulate(rows, result, {"stop": 70, "window": 90, "cap": 95, "entry": 81})
        self.assertEqual((late["entry"], late["how"]), (92, "settled_win"))


class FilterTests(unittest.TestCase):
    def rows(self, path):
        # path: list of (seconds_left, yes_ask)
        return [(secs, {"yes_ask": a, "yes_bid": a - 1, "no_ask": 101 - a, "no_bid": 100 - a})
                for secs, a in path]

    def test_hold_skips_spike(self):
        import backtest
        rows = self.rows([(150, 70), (149, 85), (148, 70)] + [(s, 70) for s in range(147, 100, -1)]
                         + [(s, 88) for s in range(100, 80, -1)])
        r = {"stop": None, "window": 180, "cap": 95, "entry": 81}
        self.assertEqual(backtest.simulate(rows, "yes", dict(r, hold=0))["secs_left"], 149)
        self.assertEqual(backtest.simulate(rows, "yes", dict(r, hold=10))["secs_left"], 90)

    def test_calm_skips_swingy(self):
        import backtest
        swingy = self.rows([(s, 40 if s % 20 < 10 else 90) for s in range(200, 30, -1)])
        steady = self.rows([(s, 90) for s in range(200, 30, -1)])
        r = {"stop": None, "window": 180, "cap": 95, "entry": 81, "calm": 15}
        self.assertIsNone(backtest.simulate(swingy, "yes", r))
        self.assertIsNotNone(backtest.simulate(steady, "yes", r))

    def test_pauses_off_when_zero(self):
        tmp = tempfile.mkdtemp()
        cfg = make_cfg(tmp)
        self.assertEqual(cfg["max_consecutive_losses"], 0)
        b = bot.Bot(cfg, data=FakeData(datetime(2030, 1, 1, tzinfo=timezone.utc)))
        b.acct.s["consecutive_losses"] = 10
        self.assertFalse(b.check_halts())
        shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
