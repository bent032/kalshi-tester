import json
import time
"""Offline tests: run with  python -m unittest -v"""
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
    cfg["require_live_prices"] = False   # most tests use fake prices; RequireLiveTests checks the real setting
    return cfg


# Rule sets that no longer trade, kept only to test the engine options they use.
OLD = [
    {"name": "wait_10s_nostop", "overrides": {"hold_seconds": 10, "stop_loss_cents": 0}},
    {"name": "streak3_ends", "overrides": {"mode": "streak", "streak_length": 3, "entry_window_seconds": 870, "entry_cutoff_seconds": 600, "entry_threshold_cents": 35, "max_entry_price_cents": 60, "stop_loss_cents": 0}},
    {"name": "baseline", "overrides": {}},
    {"name": "max_90", "overrides": {"max_entry_price_cents": 90}},
    {"name": "smart_size", "overrides": {"sizing": "smart"}},
    {"name": "avoid_news", "overrides": {"skip_times_et": [["08:20", "08:50"], ["09:20", "09:50"], ["13:50", "14:20"], ["15:50", "16:10"]]}},
    {"name": "last_90s", "overrides": {"entry_window_seconds": 90}},
    {"name": "wait_10s_60c_sol", "overrides": {"hold_seconds": 10, "stop_loss_cents": 60, "series": ["KXSOL15M"]}},
    {"name": "far_from_line", "overrides": {"min_line_distance": 2, "stop_loss_cents": 65}},
]


def named(base, name):
    """One strategy by name, from config.json or the rule sets above."""
    return next(c for c in bot.build_strategies(dict(base, strategies=base["strategies"] + OLD))
                if c["name"] == name)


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
        self.cfgs = {n: named(base, n) for n in ("baseline", "no_stop", "max_90", "last_90s", "calm_only",
                                                 "smart_size", "avoid_news")}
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

    def test_live_list(self):
        cfgs = {c["name"]: c for c in bot.build_strategies(make_cfg(self.tmp))}
        self.assertEqual(set(cfgs), {
            "wait_10s", "wait_10s_55c", "wait_10s_60c", "wait_10s_70c", "wait_10s_60c_last90",
            "wait_10s_60c_half", "wait_10s_max90", "wait_20s", "model_stop_wait10",
            "last30_95", "last30_97", "adaptive", "adaptive_wide_stop", "wait_model", "wait_model_exit70",
            "wait_model_60c_80", "calm_only", "calm_only_wait10",
            "model_stop", "no_stop"})
        self.assertEqual({c["data_dir"] for c in cfgs.values()},
                         {os.path.join(self.tmp, "round5", n) for n in cfgs})
        # a setting only counts if the engine knows it: every override must exist in the base settings
        base = make_cfg(self.tmp)
        for s in base["strategies"]:
            self.assertLessEqual(set(s["overrides"]), set(base))

    def test_same_market_different_choices(self):
        # 150s left, yes ask 93: baseline + no_stop buy; max_90 (cap) and last_90s (too early) don't
        self.at(150)
        self.data.set(93, 92)
        self.step_all()
        held = {n for n, b in self.bots.items() if b.acct.s["positions"]}
        # no coin-price data in this test, so model/underdog versions don't buy
        self.assertEqual(held, {"baseline", "no_stop", "calm_only", "smart_size", "avoid_news"})
        self.bots = {n: self.bots[n] for n in ("baseline", "no_stop", "max_90", "last_90s")}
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

    def test_backtest_skips_stale_rows(self):
        import backtest
        self.base["series"] = ["KXBTC15M"]
        rec = bot.PriceRecorder(self.base, self.data)   # not live
        for secs in (150, 120):
            self.clock.t = self.close - timedelta(seconds=secs)
            self.data.set(90, 89)
            rec.tick()
        self.data.m.update(status="settled", result="yes")
        self.clock.t = self.close + timedelta(seconds=30)
        rec.tick()
        rec.flush()
        self.assertEqual(backtest.load(rec.dir), {})

    def test_record_then_backtest(self):
        import backtest
        self.base["series"] = ["KXBTC15M"]
        self.data.m["_live"] = True          # recorded prices count only when live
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
        rows, result, info = markets["KXBTC15M-TEST"]
        self.assertEqual((len(rows), result), (6, "yes"))
        cfgs = {n: named(self.base, n) for n in ("baseline", "no_stop", "last_90s")}
        stop70 = backtest.simulate(rows, result, cfgs["baseline"])
        self.assertEqual((stop70["entry"], stop70["how"], stop70["exit"]), (90, "stop_loss", 60))
        self.assertEqual(backtest.simulate(rows, result, cfgs["no_stop"])["how"], "settled_win")
        late = backtest.simulate(rows, result, cfgs["last_90s"])
        self.assertEqual((late["entry"], late["how"]), (92, "settled_win"))

    def test_replay_bets_a_share_of_the_balance(self):
        import backtest
        cfg = {"taker_fee_rate": 0.07}
        win = {"entry": 90, "exit": 100, "how": "settled_win", "stake": 0.1}
        loss = {"entry": 90, "exit": 0, "how": "settled_loss", "stake": 0.1}
        r = backtest.replay([dict(loss, opened=0, closed=10), dict(win, opened=20, closed=30)], cfg)
        first, second = r["trades"]
        self.assertAlmostEqual(first["bet"], 100, delta=2)
        self.assertAlmostEqual(second["bet"], 90, delta=2)          # 10% of the $900 left
        self.assertAlmostEqual(r["end"], 1000 + first["pnl"] + second["pnl"])
        # money in an open trade can't be bet again
        r = backtest.replay([dict(win, opened=0, closed=30), dict(win, opened=5, closed=30)], cfg)
        self.assertLess(r["trades"][1]["bet"], 91)


class FilterTests(unittest.TestCase):
    def rows(self, path):
        # path: list of (seconds_left, yes_ask)
        return [(secs, {"yes_ask": a, "yes_bid": a - 1, "no_ask": 101 - a, "no_bid": 100 - a})
                for secs, a in path]

    def cfg(self, name):
        with open(os.path.join(bot.HERE, "config.json")) as f:
            return named(dict(json.load(f), data_dir=tempfile.gettempdir()), name)

    def test_hold_skips_spike(self):
        import backtest
        rows = self.rows([(150, 70), (149, 85), (148, 70)] + [(s, 70) for s in range(147, 100, -1)]
                         + [(s, 88) for s in range(100, 80, -1)])
        self.assertEqual(backtest.simulate(rows, "yes", self.cfg("no_stop"))["secs_left"], 149)
        self.assertEqual(backtest.simulate(rows, "yes", self.cfg("wait_10s_nostop"))["secs_left"], 90)

    def test_calm_skips_swingy(self):
        import backtest
        swingy = self.rows([(s, 40 if s % 20 < 10 else 90) for s in range(200, 30, -1)])
        steady = self.rows([(s, 90) for s in range(200, 30, -1)])
        self.assertIsNone(backtest.simulate(swingy, "yes", self.cfg("calm_only")))
        self.assertIsNotNone(backtest.simulate(steady, "yes", self.cfg("calm_only")))

    def test_hold_restarts_after_losing_sight_or_changing_side(self):
        import signals as sig
        cfg, held = self.cfg("wait_10s"), {}
        yes = {"yes_ask": 88, "yes_bid": 87, "no_ask": 13, "no_bid": 12}
        no = {"yes_ask": 13, "yes_bid": 12, "no_ask": 88, "no_bid": 87}

        def ok(t, side, q):
            return sig.extra_filter(cfg, held, "T", side, q, {}, t, bot.pick_entry) is None
        self.assertFalse(any(ok(t, "yes", yes) for t in range(10)))
        self.assertTrue(ok(10, "yes", yes))
        self.assertFalse(ok(11, "no", no))                       # other side: start over
        self.assertFalse(any(ok(t, "no", no) for t in range(12, 20)))
        self.assertFalse(ok(25, "no", no))                       # 6s without live prices: start over

    def test_far_from_line(self):
        import signals as sig
        cfg = self.cfg("far_from_line")
        q = {"yes_ask": 88, "yes_bid": 87, "no_ask": 13, "no_bid": 12}

        def ok(z, side="yes"):
            return sig.extra_filter(cfg, {}, "T", side, q, {"line_z": z}, 0, bot.pick_entry) is None
        self.assertTrue(ok(2.5))
        self.assertFalse(ok(1.5))
        self.assertFalse(ok(None))
        self.assertTrue(ok(-2.5, "no"))
        hist = [(t, 100 + 0.01 * (t % 2)) for t in range(60)]
        self.assertGreater(sig.line_distance(hist, 99, 160, 60), 2)
        self.assertLess(sig.line_distance(hist, 101, 160, 60), -2)
        self.assertIsNone(sig.line_distance(hist[:5], 99, 160, 60))

    def test_adaptive_changes_with_conditions(self):
        import signals as sig
        cfg = self.cfg("adaptive")
        q = {"yes_ask": 79, "yes_bid": 78, "no_ask": 22, "no_bid": 21}
        sunday = datetime(2026, 12, 27, 13, 30, tzinfo=timezone.utc)
        monday = datetime(2026, 12, 28, 13, 30, tzinfo=timezone.utc)       # 8:30am New York

        def at(info, close=sunday, q=q):
            c = sig.adapt(cfg, q, info, close)
            return c["warning_points"], c["entry_threshold_cents"], c["hold_seconds"], sig.stop_price(c, 90)
        self.assertEqual(at({}), (0, 78, 10, 60))
        self.assertEqual(at({"swing": 20}), (1, 81, 15, 55))
        self.assertEqual(at({}, monday), (1, 81, 15, 55))
        self.assertEqual(at({"jump_z": -3})[0], 1)
        self.assertEqual(at({}, q=dict(q, yes_bid=75))[0], 1)
        self.assertEqual(at({"swing": 40})[0], 2)
        for swing, ok in ((20, True), (40, False)):
            c, held = sig.adapt(cfg, dict(q, yes_ask=90, yes_bid=89), {"swing": swing}, sunday), {}
            for t in range(16):
                why = sig.extra_filter(c, held, "T", "yes", dict(q, yes_ask=90, yes_bid=89), {}, t, bot.pick_entry)
            self.assertEqual(why is None, ok)
        self.assertIs(sig.adapt(self.cfg("baseline"), q, {}, sunday).get("warning_points"), None)

    def test_adaptive_stop_is_set_when_buying(self):
        tmp = tempfile.mkdtemp()
        close = datetime(2026, 12, 20, 15, 15, tzinfo=timezone.utc)        # a Sunday
        clock = Clock(close)
        orig, bot.now_utc = bot.now_utc, clock
        try:
            cfg = named(make_cfg(tmp), "adaptive")
            data = FakeData(close)
            b = bot.Bot(cfg, data=data)
            data.set(90, 89)
            for s in range(150, 138, -1):
                clock.t = close - timedelta(seconds=s)
                b.step()
            self.assertEqual(b.acct.s["positions"][0]["stop_cents"], 60)
            clock.t = close - timedelta(seconds=100)
            data.set(63, 62)
            b.step()
            self.assertEqual(len(b.acct.s["positions"]), 1)
            data.set(60, 59)
            b.step()
            self.assertEqual(b.acct.s["trades"][0]["exit_how"], "stop_loss")
        finally:
            bot.now_utc = orig
            shutil.rmtree(tmp)

    def test_last_30_seconds(self):
        import signals as sig
        cfg = self.cfg("last30_95")
        q = {"yes_ask": 96, "yes_bid": 95, "no_ask": 5, "no_bid": 4}
        self.assertEqual(sig.decide(cfg, q, {"model_p": 0.96}, bot.pick_entry)[0], "yes")
        self.assertIsNone(sig.decide(cfg, q, {"model_p": 0.94}, bot.pick_entry)[0])
        self.assertIsNone(sig.decide(cfg, q, {}, bot.pick_entry)[0])
        self.assertIsNone(sig.decide(self.cfg("last30_97"), q, {"model_p": 0.98}, bot.pick_entry)[0])   # over 95c
        import backtest
        rows = [(s, dict(q), 0.97, None, None) for s in range(60, 0, -1)]
        self.assertEqual(backtest.simulate(rows, "yes", cfg)["secs_left"], 30)

    def test_streak_bets_against_three_in_a_row(self):
        import signals as sig
        cfg = self.cfg("streak3_ends")
        q = {"yes_ask": 52, "yes_bid": 51, "no_ask": 49, "no_bid": 48}

        def side(*prev, q=q):
            return sig.decide(cfg, q, {"prev_results": list(prev)}, bot.pick_entry)[0]
        self.assertEqual(side("yes", "yes", "yes", "no", None), "no")
        self.assertEqual(side("no", "no", "no"), "yes")
        self.assertIsNone(side("yes", "yes", "no"))
        self.assertIsNone(side("yes", None, "yes"))              # a result is missing: don't guess
        self.assertIsNone(side("yes", "yes"))
        self.assertIsNone(side("yes", "yes", "yes", q=dict(q, no_ask=61)))
        self.assertIsNone(sig.decide(cfg, q, {}, bot.pick_entry)[0])

    def test_one_coin_strategy(self):
        import backtest
        row = [(s, {"yes_ask": 90, "yes_bid": 89, "no_ask": 11, "no_bid": 10}, None, None, None)
               for s in range(180, 0, -1)]
        markets = {s: (row, "yes", {"series": s, "close_time": "2026-12-21T15:00:00Z", "prev_results": []})
                   for s in ("KXBTC15M", "KXSOL15M")}
        count = lambda n: len(backtest.run_strategy(markets, self.cfg(n))["trades"])
        self.assertEqual((count("wait_10s_60c"), count("wait_10s_60c_sol")), (1, 1))
        self.assertEqual(self.cfg("wait_10s_60c_sol")["series"], ["KXSOL15M"])

    def test_live_strats_trade_bitcoin_only(self):
        base = make_cfg(tempfile.gettempdir())
        self.assertEqual({tuple(c["series"]) for c in bot.build_strategies(base)}, {("KXBTC15M",)})

    def test_recorder_knows_previous_results(self):
        tmp = tempfile.mkdtemp()
        close = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
        orig, bot.now_utc = bot.now_utc, Clock(close - timedelta(seconds=800))
        try:
            base = make_cfg(tmp)
            base["series"] = ["KXBTC15M"]
            data = FakeData(close)
            data.set(50, 49)
            iso = lambda k: (close - timedelta(minutes=15 * k)).strftime("%Y-%m-%dT%H:%M:%SZ")
            rec = bot.PriceRecorder(base, data)
            rec.save_result("A", "KXBTC15M", iso(2), "yes")
            data.recent_results = lambda series: [("A", iso(2), "yes"), ("B", iso(1), "yes"), ("C", iso(3), "yes")]
            rec.catch_up(times=(0,))
            for _ in range(100):
                if len(rec.found) == 3:
                    break
                time.sleep(0.02)
            rec.tick()
            self.assertEqual(rec.info("KXBTC15M-TEST")["prev_results"], ["yes", "yes", "yes", None, None])
            again = bot.PriceRecorder(base, data)                    # next run reads them from the file
            again.tick()
            self.assertEqual(again.info("KXBTC15M-TEST")["prev_results"][:3], ["yes"] * 3)
            with open(rec.results_path) as f:
                self.assertEqual(len(f.readlines()), 4)              # header + one line per market
        finally:
            bot.now_utc = orig
            shutil.rmtree(tmp)

    def test_pauses_off_when_zero(self):
        tmp = tempfile.mkdtemp()
        cfg = make_cfg(tmp)
        self.assertEqual(cfg["max_consecutive_losses"], 0)
        b = bot.Bot(cfg, data=FakeData(datetime(2030, 1, 1, tzinfo=timezone.utc)))
        b.acct.s["consecutive_losses"] = 10
        self.assertFalse(b.check_halts())
        shutil.rmtree(tmp)


class SignalTests(unittest.TestCase):
    def hist(self, start_price, step, n=120, t0=1000.0):
        return [(t0 + i, start_price + step * i + (5 if i % 2 else -5)) for i in range(n)]

    def test_model_far_above_target(self):
        import signals as sig
        h = self.hist(100000, 0)           # BTC ~100k, jiggling +-$5
        now = h[-1][0]
        self.assertGreater(sig.model_prob_yes(h, 99000, now + 120, now), 0.99)
        self.assertLess(sig.model_prob_yes(h, 101000, now + 120, now), 0.01)
        mid = sig.model_prob_yes(h, 100000, now + 120, now)
        self.assertTrue(0.3 < mid < 0.7)

    def test_model_momentum(self):
        import signals as sig
        up = self.hist(100000, 2)          # rising $2/s
        down = self.hist(100240, -2)       # falling $2/s, same last price
        now = up[-1][0]
        target = up[-1][1]
        self.assertGreater(sig.model_prob_yes(up, target, now + 150, now, momentum_weight=0.5),
                           sig.model_prob_yes(down, target, now + 150, now, momentum_weight=0.5))

    def test_model_needs_data(self):
        import signals as sig
        self.assertIsNone(sig.model_prob_yes([(1, 100)] * 5, 100, 200, 100))

    def test_target_price(self):
        import signals as sig
        self.assertEqual(sig.target_price({"floor_strike": 80811.49}), 80811.49)
        self.assertEqual(sig.target_price({"yes_sub_title": "Target Price: $80,811.49"}), 80811.49)

    def cfg(self, **kw):
        c = make_cfg(tempfile.mkdtemp())
        c.update(kw)
        return c

    def test_decide_model_filter(self):
        import signals as sig
        q = {"yes_ask": 88, "no_ask": 13, "yes_bid": 87, "no_bid": 12}
        c = self.cfg(model_min_prob=0.9)
        self.assertEqual(sig.decide(c, q, {"model_p": 0.95}, bot.pick_entry)[0], "yes")
        self.assertIsNone(sig.decide(c, q, {"model_p": 0.80}, bot.pick_entry)[0])
        self.assertIsNone(sig.decide(c, q, {}, bot.pick_entry)[0])

    def test_decide_predict(self):
        import signals as sig
        q = {"yes_ask": 70, "no_ask": 31, "yes_bid": 69, "no_bid": 30}
        c = self.cfg(mode="predict")
        self.assertEqual(sig.decide(c, q, {"model_p": 0.85}, bot.pick_entry)[0], "yes")   # 85 vs 70
        self.assertIsNone(sig.decide(c, q, {"model_p": 0.72}, bot.pick_entry)[0])         # edge 2c
        self.assertIsNone(sig.decide(c, q, {"model_p": 0.40}, bot.pick_entry)[0])         # no 60% < 75%

    def test_decide_underdog(self):
        import signals as sig
        q = {"yes_ask": 88, "no_ask": 12, "yes_bid": 87, "no_bid": 11}
        c = self.cfg(mode="underdog")
        self.assertEqual(sig.decide(c, q, {"swing": 40}, bot.pick_entry)[0], "no")
        self.assertIsNone(sig.decide(c, q, {"swing": 10}, bot.pick_entry)[0])

    def test_smart_sizing(self):
        import signals as sig
        q = {"yes_ask": 90, "no_ask": 11, "yes_bid": 89, "no_bid": 10}
        c = self.cfg(sizing="smart")
        self.assertEqual(sig.decide(c, q, {"model_p": 0.98, "swing": 5}, bot.pick_entry)[2], 0.12)
        self.assertEqual(sig.decide(c, q, {"model_p": 0.93, "swing": 5}, bot.pick_entry)[2], 0.10)
        self.assertEqual(sig.decide(c, q, {"model_p": 0.98, "swing": 30}, bot.pick_entry)[2], 0.08)
        self.assertEqual(sig.decide(c, q, {"model_p": 0.85, "swing": 5}, bot.pick_entry)[2], 0.075)


class FillAndExitTests(unittest.TestCase):
    BOOK = {"orderbook": {"yes": [[60, 50], [62, 30]], "no": [[10, 40], [12, 20], [8, 500]]}}

    def test_parse_and_walk_book(self):
        book = bot.parse_book(self.BOOK)
        self.assertEqual(book["yes"][0], (62, 30))           # best bid first
        # YES asks = 100 - NO bids: 88c x20, 90c x40, 92c x500
        n, avg = bot.walk_buy(book, "yes", 50.0, 91)        # $50, max 91c
        self.assertEqual(n, 20 + 36)                          # 20 @88 = $17.60, then $32.40 buys 36 @90
        self.assertAlmostEqual(avg, (20 * 88 + 36 * 90) / 56, places=1)
        self.assertEqual(bot.walk_sell(book, "yes", 40), round((30 * 62 + 10 * 60) / 40, 2))
        self.assertEqual(bot.walk_sell(book, "yes", 100), round((30 * 62 + 50 * 60 + 20 * 55) / 100, 2))

    def test_fp_book(self):
        book = bot.parse_book({"orderbook_fp": {"yes_dollars": [["0.4500", "10.00"]], "no_dollars": [["0.5000", "5.00"]]}})
        self.assertEqual(book, {"yes": [(45.0, 10.0)], "no": [(50.0, 5.0)]})

    def exit(self, **cfg_over):
        import signals as sig
        cfg = {"stop_loss_cents": 0}
        cfg.update(cfg_over)
        return lambda bid, held=0, p=None: sig.exit_signal(
            cfg, {"side": "yes", "entry_cents": 50}, {"yes_bid": bid}, {"model_p": p}, held)

    def test_scalp_exits(self):
        ex = self.exit(scalp_target_cents=6, scalp_stop_cents=6, scalp_max_hold_seconds=30)
        self.assertEqual(ex(56)[0], "scalp_profit")
        self.assertEqual(ex(44)[0], "scalp_stop")
        self.assertEqual(ex(51, held=31)[0], "scalp_timeout")
        self.assertIsNone(ex(51, held=5))

    def test_model_stop_before_price_crash(self):
        ex = self.exit(model_stop_prob=0.6)
        self.assertEqual(ex(80, p=0.55)[0], "model_stop")   # Kalshi still 80c, model already worried
        self.assertIsNone(ex(80, p=0.9))

    def test_jump_and_lag_entry(self):
        import signals as sig
        hist = [(1000.0 + i, 100000 + (3 if i % 2 else -3)) for i in range(120)]
        hist += [(1120.0 + i, 100000 + 40 * (i + 1)) for i in range(5)]   # sharp jump up
        z = sig.jump_z(hist, hist[-1][0])
        self.assertGreater(z, 3)
        cfg = make_cfg(tempfile.mkdtemp())
        cfg.update(mode="lag")
        q = {"yes_ask": 55, "yes_bid": 54, "no_ask": 46, "no_bid": 45}
        self.assertEqual(sig.decide(cfg, q, {"jump_z": z, "model_p": 0.75}, bot.pick_entry)[0], "yes")
        self.assertIsNone(sig.decide(cfg, q, {"jump_z": z, "model_p": 0.58}, bot.pick_entry)[0])  # caught up
        self.assertIsNone(sig.decide(cfg, q, {"jump_z": 1.0, "model_p": 0.75}, bot.pick_entry)[0])

    def test_follow_btc(self):
        import signals as sig
        cfg = make_cfg(tempfile.mkdtemp())
        cfg.update(mode="follow_btc")
        q = {"yes_ask": 50, "yes_bid": 49, "no_ask": 51, "no_bid": 50}
        self.assertEqual(sig.decide(cfg, q, {"btc_jump_z": -4, "jump_z": 0.2, "mid_move5": 0}, bot.pick_entry)[0], "no")
        self.assertIsNone(sig.decide(cfg, q, {"btc_jump_z": -4, "jump_z": -3, "mid_move5": 0}, bot.pick_entry)[0])
        self.assertIsNone(sig.decide(cfg, q, {"btc_jump_z": -4, "is_btc": True}, bot.pick_entry)[0])

    def test_news_window(self):
        import signals as sig
        w = [["09:20", "09:50"]]
        self.assertTrue(sig.in_skip_window(datetime(2026, 12, 21, 14, 30, tzinfo=timezone.utc), w))   # Mon 9:30 NY
        self.assertFalse(sig.in_skip_window(datetime(2026, 12, 21, 15, 30, tzinfo=timezone.utc), w))
        self.assertFalse(sig.in_skip_window(datetime(2026, 12, 19, 14, 30, tzinfo=timezone.utc), w))  # Saturday


class LiveFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = make_cfg(self.tmp)
        self.close = datetime(2026, 12, 21, 15, 15, tzinfo=timezone.utc)
        self.clock = Clock(self.close - timedelta(seconds=120))
        self._orig, bot.now_utc = bot.now_utc, self.clock
        self.data = FakeData(self.close)

    def tearDown(self):
        bot.now_utc = self._orig
        shutil.rmtree(self.tmp)

    def test_limit_order_fills_or_cancels(self):
        self.cfg.update(limit_improve_cents=2)
        b = bot.Bot(self.cfg, data=self.data)
        self.data.set(90, 89)
        b.step()
        self.assertEqual(b.pending["KXBTC15M-TEST"]["limit"], 88)
        self.clock.t += timedelta(seconds=3)
        self.data.set(88, 87)                     # a seller came down to 88
        b.step()
        pos = b.acct.s["positions"][0]
        self.assertEqual(pos["entry_cents"], 88)
        self.assertLess(pos["entry_fee"], bot.taker_fee(pos["contracts"], 88, 0.07))   # maker fee

    def test_limit_cancel(self):
        self.cfg.update(limit_improve_cents=2)
        b = bot.Bot(self.cfg, data=self.data)
        self.data.set(90, 89)
        b.step()
        self.clock.t += timedelta(seconds=20)
        b.step()
        self.assertEqual((b.pending, b.acct.s["positions"]), ({}, []))
        b.step()
        self.assertEqual(b.acct.s["positions"], [])   # one try per market

    def test_realistic_fill_uses_book(self):
        self.cfg.update(realistic_fills=True)

        class BookData(FakeData):
            def orderbook(self, t):
                return bot.parse_book({"orderbook": {"yes": [[89, 5], [80, 1000]], "no": [[10, 30], [9, 1000]]}})
        d = BookData(self.close)
        d.set(90, 89)
        b = bot.Bot(self.cfg, data=d)
        b.step()
        pos = b.acct.s["positions"][0]           # $100: 30 @ 90c, then 80 @ 91c
        self.assertEqual(pos["contracts"], 30 + 80)
        self.assertGreater(pos["entry_cents"], 90)
        self.clock.t += timedelta(seconds=30)
        d.set(70, 69)                             # yes bid 69 < 70 stop -> sell into the book
        b.step()
        t = b.acct.s["trades"][0]
        self.assertEqual(t["exit_how"], "stop_loss")
        self.assertAlmostEqual(t["exit_cents"], round((5 * 89 + 105 * 80) / 110, 2))

    def test_scalp_reenters_same_market(self):
        self.cfg.update(mode="lag", entry_window_seconds=840, stop_loss_cents=0, scalp_target_cents=6,
                        scalp_stop_cents=6, scalp_max_hold_seconds=30, max_trades_per_market=5)

        class State:
            z = 4

            def info(s, t):
                return {"jump_z": s.z, "model_p": 0.8}
        st = State()
        b = bot.Bot(self.cfg, data=self.data, state=st)
        self.data.set(60, 59)
        b.step()
        self.assertEqual(len(b.acct.s["positions"]), 1)
        self.clock.t += timedelta(seconds=5)
        self.data.set(67, 66)                     # Kalshi caught up: +6c -> scalp profit
        b.step()
        self.assertEqual(b.acct.s["trades"][0]["exit_how"], "scalp_profit")
        self.clock.t += timedelta(seconds=11)     # after cooldown, another jump
        self.data.set(60, 59)
        b.step()
        self.assertEqual(len(b.acct.s["positions"]), 1)


class SpeedTests(unittest.TestCase):
    def test_live_book_prices_and_batching(self):
        class Inner:
            def __init__(s):
                s.calls = []
                close = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
                s.mk = {f"KX{c}15M": {"ticker": f"KX{c}15M-T", "close_time": close,
                                      "yes_bid_dollars": "0.3000", "yes_ask_dollars": "0.3100"}   # stale summary
                        for c in ("BTC", "ETH", "SOL")}

            def open_markets(s, series):
                s.calls.append("open")
                return [dict(s.mk[series])]

            def markets_by_ticker(s, tickers):
                s.calls.append("summary")
                return [dict(m) for m in s.mk.values() if m["ticker"] in tickers]

            def orderbooks(s, tickers):
                s.calls.append("books")
                return {t: bot.parse_book({"orderbook": {"yes": [[88, 10]], "no": [[11, 10]]}}) for t in tickers}

            def market(s, t):
                s.calls.append("one")
                return {}
        inner = Inner()
        d = bot.CachedData(inner, ttl=10)
        series = list(inner.mk)
        d.refresh(series)
        self.assertEqual(inner.calls, ["open", "open", "open", "books"])
        inner.calls.clear()
        d.refresh(series)                                  # next tick: only live order books
        self.assertEqual(inner.calls, ["books"])
        q = bot.quote(d.open_markets("KXETH15M")[0])       # live prices, not the stale 30c summary
        self.assertEqual((q["yes_bid"], q["yes_ask"], q["no_bid"], q["no_ask"]), (88, 89, 11, 12))
        self.assertEqual(bot.quote(d.market("KXSOL15M-T"))["yes_bid"], 88)
        self.assertIs(d.orderbook("KXSOL15M-T"), d.books["KXSOL15M-T"][1])   # fills use the same snapshot
        self.assertNotIn("one", inner.calls)
        for k in list(d.summary):                          # 5s later: summaries refreshed in one request
            d.summary[k] = (d.summary[k][0] - 6, d.summary[k][1])
        inner.calls.clear()
        d.refresh(series)
        self.assertEqual(inner.calls, ["summary", "books"])

    def test_strategies_never_get_stale_summary_when_live(self):
        class Inner:
            def market(s, t):
                return {"ticker": t, "yes_bid_dollars": "0.3000", "yes_ask_dollars": "0.3100"}
        d = bot.CachedData(Inner())
        d.summary["X"] = (time.time(), {"ticker": "X", "yes_bid_dollars": "0.3000", "yes_ask_dollars": "0.3100"})
        d.books["X"] = (time.time() - 1.5, bot.parse_book({"orderbook": {"yes": [[88, 5]], "no": [[11, 5]]}}))
        d.cache[("m", "X")] = (time.time() - 1.5, d._with_live_prices("X", d.summary["X"][1]))
        self.assertEqual(bot.quote(d.market("X"))["yes_bid"], 88)   # 1.5s-old live book beats the summary

    def test_useless_batch_reply_falls_back(self):
        class Inner:
            calls = []

            def orderbooks(s, tickers):             # what Kalshi likely did with "A,B": junk key
                return {",".join(tickers): bot.parse_book({"orderbook_fp": {"yes_dollars": [], "no_dollars": []}})}

            def orderbook(s, t):
                s.calls.append(t)
                return bot.parse_book({"orderbook_fp": {"yes_dollars": [["0.4100", "10.00"]],
                                                        "no_dollars": [["0.5800", "10.00"]]}})
        inner = Inner()
        d = bot.CachedData(inner)
        d._fetch_books(["A", "B"])
        self.assertFalse(d.batch_books_ok)
        self.assertEqual(sorted(inner.calls), ["A", "B"])
        self.assertEqual(bot.book_quote(d.books["A"][1])["yes_bid"], 41.0)

    def test_batch_request_uses_repeated_tickers(self):
        k = bot.KalshiData(["https://example.com/trade-api/v2"])
        k.use_urllib = False
        seen = []
        k._get_keepalive = lambda base, pq: seen.append(pq) or {"orderbooks": [
            {"ticker": "A", "orderbook_fp": {"yes_dollars": [["0.4000", "1.00"]], "no_dollars": []}}]}
        k.orderbooks(["A", "B"])
        self.assertEqual(seen[0], "/markets/orderbooks?tickers=A&tickers=B")
        k.markets_by_ticker(["A", "B"])
        self.assertIn("tickers=A,B", seen[1])

    def test_books_fall_back_to_one_at_a_time(self):
        class Inner:
            calls = []

            def orderbooks(s, t):
                raise ConnectionError("Kalshi API unreachable: HTTP 401")

            def orderbook(s, t):
                s.calls.append(t)
                return bot.parse_book({"orderbook": {"yes": [[50, 1]], "no": [[49, 1]]}})
        inner = Inner()
        d = bot.CachedData(inner)
        d._fetch_books(["A", "B"])
        self.assertFalse(d.batch_books_ok)
        self.assertEqual(inner.calls, ["A", "B"])

    def test_model_clamped(self):
        import signals as sig
        h = [(1000.0 + i, 100000 + (1 if i % 2 else -1)) for i in range(120)]
        p = sig.model_prob_yes(h, 90000, h[-1][0] + 120, h[-1][0], clamp=0.02)
        self.assertEqual(p, 0.98)

    def test_stream_message_and_feed(self):
        import signals as sig
        st = sig.CoinbaseStream(["BTC"], start=False)
        st.handle(json.dumps({"type": "ticker", "product_id": "BTC-USD", "price": "101234.5"}))
        st.handle(json.dumps({"type": "heartbeat"}))
        self.assertIsNone(st.latest("BTC"))                # not marked connected yet
        st.connected = True
        self.assertEqual(st.latest("BTC"), 101234.5)
        feed = sig.SpotFeed(sources=[lambda c: 1 / 0], stream=st)
        self.assertEqual(feed.get("BTC", 1000.0), 101234.5)
        self.assertEqual(len(feed.history("BTC")), 1)
        st.connected = False                                # stream down -> REST (which fails here)
        self.assertIsNone(feed.get("BTC", 1001.0))

    def test_recorder_one_row_per_second(self):
        tmp = tempfile.mkdtemp()
        base = make_cfg(tmp)
        base["series"] = ["KXBTC15M"]
        close = datetime(2026, 12, 21, 15, 15, tzinfo=timezone.utc)
        clock = Clock(close - timedelta(seconds=100))
        orig, bot.now_utc = bot.now_utc, clock
        try:
            data = FakeData(close)
            data.set(90, 89)
            rec = bot.PriceRecorder(base, data)
            for k in range(8):                              # 8 ticks, 0.25s apart = 2 seconds
                clock.t = close - timedelta(seconds=100 - k * 0.25)
                rec.tick()
            self.assertEqual(len(rec.buf), 2)
            self.assertEqual(len(rec.live["KXBTC15M-TEST"]["mids"]), 8)
        finally:
            bot.now_utc = orig
            shutil.rmtree(tmp)


class ReactionTests(unittest.TestCase):
    def test_new_market_joined_quickly(self):
        """The next market often isn't listed the moment the old one closes: keep looking every second."""
        class Inner:
            listed = False
            calls = 0

            def open_markets(s, series):
                s.calls += 1
                close = (datetime.now(timezone.utc) + timedelta(minutes=14)).isoformat()
                return [{"ticker": "NEW", "close_time": close}] if s.listed else []

            def orderbook(s, t):
                return bot.parse_book({"orderbook": {"yes": [[50, 1]], "no": [[49, 1]]}})
        inner = Inner()
        d = bot.CachedData(inner)
        d.refresh(["KXBTC15M"])
        inner.listed = True
        d.refresh(["KXBTC15M"])                             # under a second later: no need to ask again
        self.assertEqual(inner.calls, 1)
        d.current["KXBTC15M"] = (time.time() - 1.1, [])
        d.refresh(["KXBTC15M"])
        self.assertTrue(d.open_markets("KXBTC15M")[0]["_live"])

    def test_slow_lookup_does_not_block_prices(self):
        import threading
        release = threading.Event()

        class Inner:
            def open_markets(s, series):
                release.wait(5)
                close = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
                return [{"ticker": "T", "close_time": close}]

            def orderbook(s, t):
                return bot.parse_book({"orderbook": {"yes": [[50, 1]], "no": [[49, 1]]}})
        d = bot.CachedData(Inner(), background=True)
        t0 = time.time()
        d.refresh(["KXBTC15M"])
        self.assertLess(time.time() - t0, 1)
        self.assertEqual(d.open_markets("KXBTC15M"), [])
        release.set()
        d.jobs["markets KXBTC15M"].result(timeout=5)
        d.refresh(["KXBTC15M"])
        self.assertTrue(d.open_markets("KXBTC15M")[0]["_live"])

    def test_batch_books_retried_after_a_minute(self):
        class Inner:
            def orderbooks(s, ts):
                return {t: bot.parse_book({"orderbook": {"yes": [[50, 1]], "no": [[49, 1]]}}) for t in ts}
        d = bot.CachedData(Inner())
        d.batch_books_ok, d.batch_retry_at = False, time.time() - 1
        d._fetch_books(["A"])
        self.assertTrue(d.batch_books_ok)
        self.assertIn("A", d.books)

    def test_coin_jump_wakes_the_bot(self):
        import signals as sig
        st = sig.CoinbaseStream(["BTC"], start=False)

        def price(p):
            st.handle(json.dumps({"type": "ticker", "product_id": "BTC-USD", "price": str(p)}))
        price(100000)
        st.mark()
        price(100005)
        self.assertFalse(st.wait_for_jump(0))               # normal wiggle
        price(100030)
        self.assertTrue(st.wait_for_jump(0))                # sharp move: check now
        st.mark()
        self.assertFalse(st.wait_for_jump(0))

    def test_faster_checks_keep_the_models_sampling(self):
        import signals as sig
        feed = sig.SpotFeed()
        for k in range(41):                                 # 4 checks a second for 10 seconds
            feed._add("BTC", 1000 + k * 0.25, 100 + k)
        h = feed.history("BTC")
        self.assertLessEqual(len(h), 22)                    # still about 2 points a second
        self.assertEqual(h[-1], (1010.0, 140))              # newest price always there


class RequireLiveTests(unittest.TestCase):
    def test_no_trades_or_exits_on_stale_prices(self):
        tmp = tempfile.mkdtemp()
        cfg = make_cfg(tmp)
        cfg.update(require_live_prices=True)
        close = datetime(2026, 12, 21, 15, 15, tzinfo=timezone.utc)
        clock = Clock(close - timedelta(seconds=120))
        orig, bot.now_utc = bot.now_utc, clock
        try:
            d = FakeData(close)                  # FakeData prices are NOT marked live
            d.set(90, 89)
            b = bot.Bot(cfg, data=d)
            b.step()
            self.assertEqual(b.acct.s["positions"], [])
            self.assertGreater(b.no_live, 0)
            d.m["_live"] = True                  # live prices arrive -> it trades
            b.step()
            self.assertEqual(len(b.acct.s["positions"]), 1)
            del d.m["_live"]
            d.set(50, 49)                        # stale crash: must NOT stop out on it
            clock.t += timedelta(seconds=10)
            b.step()
            self.assertEqual(b.acct.s["trades"], [])
            d.m["_live"] = True                  # live crash: now it sells
            b.step()
            self.assertEqual(b.acct.s["trades"][0]["exit_how"], "stop_loss")
        finally:
            bot.now_utc = orig
            shutil.rmtree(tmp)


class DualScoreTests(unittest.TestCase):
    def test_real_vs_simple_pnl(self):
        tmp = tempfile.mkdtemp()
        cfg = make_cfg(tmp)
        cfg.update(realistic_fills=True)
        close = datetime(2026, 12, 21, 15, 15, tzinfo=timezone.utc)
        clock = Clock(close - timedelta(seconds=120))
        orig, bot.now_utc = bot.now_utc, clock
        try:
            class BookData(FakeData):
                def orderbook(self, t):
                    return bot.parse_book({"orderbook": {"yes": [[69, 5], [60, 1000]], "no": [[10, 30], [9, 1000]]}})
            d = BookData(close)
            d.set(90, 89)
            b = bot.Bot(cfg, data=d)
            b.step()
            pos = b.acct.s["positions"][0]
            self.assertEqual(pos["ideal_entry"], 90)
            self.assertGreater(pos["entry_cents"], 90)
            clock.t += timedelta(seconds=10)
            d.set(70, 69)                                   # bid 69 < 70 stop
            b.step()
            t = b.acct.s["trades"][0]
            self.assertEqual(t["ideal_exit"], 69)
            self.assertLess(t["exit_cents"], 69)            # real sale walked down the book
            self.assertGreater(t["pnl_simple"], t["pnl"])   # simple fills look better
        finally:
            bot.now_utc = orig
            shutil.rmtree(tmp)


class LongTestTests(unittest.TestCase):
    """What a 30-day test needs: no trade limit, and log files that stay small enough for GitHub."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_trade_limit(self):
        cfg = make_cfg(self.tmp)
        self.assertEqual(cfg["stop_after_trades"], 0)
        b = bot.Bot(cfg, data=object())
        b.acct.s["trades"] = [{"pnl": 1.0}] * 5000
        self.assertFalse(b.check_halts())
        b.cfg["stop_after_trades"] = 100
        self.assertTrue(b.check_halts())

    def test_old_decisions_are_dropped(self):
        path = os.path.join(self.tmp, "decisions.csv")
        log = bot.Log({"data_dir": self.tmp})
        for i in range(200):
            log.decision(ticker=f"T{i}", action="WAIT")
        with open(path) as f:
            before = f.read().splitlines()
        orig, bot.Log.MAX_DECISION_BYTES = bot.Log.MAX_DECISION_BYTES, 4000
        try:
            bot.Log({"data_dir": self.tmp})
        finally:
            bot.Log.MAX_DECISION_BYTES = orig
        with open(path) as f:
            after = f.read().splitlines()
        self.assertLessEqual(os.path.getsize(path), 4000)
        self.assertEqual(after[0], before[0])
        self.assertGreater(len(after), 10)
        self.assertEqual(after[1:], before[-(len(after) - 1):])   # whole newest rows


class LiveStatusTests(unittest.TestCase):
    def test_balances_count_open_trades_and_change_this_run(self):
        import live_status
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "round5", "wait_10s"))
        with open(os.path.join(tmp, "round5", "wait_10s", "paper_state.json"), "w") as f:
            json.dump({"balance": 950.0, "positions": [{"cost": 99.0, "entry_fee": 1.0}],
                       "trades": [{"pnl": 60.0}, {"pnl": -10.0}]}, f)
        rows = {v["name"]: v for v in live_status.balances(tmp)}
        self.assertEqual(rows["wait_10s"], {"name": "wait_10s", "balance": 1050.0, "trades": 2, "wins": 1,
                                           "open_trades": 1})
        self.assertEqual(rows["wait_20s"]["balance"], 1000.0)          # no trades yet
        orig, live_status.balances = live_status.balances, lambda: [dict(rows["wait_10s"])]
        try:
            st = live_status.status({"started": "a", "ends_about": "b",
                                     "versions": {"wait_10s": {"balance": 1020.0, "trades": 1}}})
        finally:
            live_status.balances = orig
            shutil.rmtree(tmp)
        self.assertEqual((st["versions"][0]["change_this_run"], st["versions"][0]["trades_this_run"]), (30.0, 1))
        self.assertIn("| wait_10s | $1,050.00 | +30.00 | 2 | 1 | 1 |", live_status.table(st))


class TakeProfitTests(unittest.TestCase):
    def test_underdog_take_profit(self):
        tmp = tempfile.mkdtemp()
        cfg = make_cfg(tmp)
        cfg.update(mode="underdog", stop_loss_cents=0, take_profit_multiple=3)
        start = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
        close = start + timedelta(minutes=15)
        clock = Clock(close - timedelta(seconds=120))
        orig, bot.now_utc = bot.now_utc, clock
        try:
            data = FakeData(close)

            class State:
                def info(self, t):
                    return {"swing": 40}
            b = bot.Bot(cfg, data=data, state=State())
            data.set(90, 89)                  # no ask 11 -> underdog buys NO at 11
            b.step()
            pos = b.acct.s["positions"][0]
            self.assertEqual((pos["side"], pos["entry_cents"]), ("no", 11))
            clock.t = close - timedelta(seconds=60)
            data.set(66, 65)                  # no bid 34 >= 33 -> take profit
            b.step()
            t = b.acct.s["trades"][0]
            self.assertEqual((t["exit_how"], t["exit_cents"]), ("take_profit", 34))
            self.assertGreater(t["pnl"], 0)
        finally:
            bot.now_utc = orig
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
