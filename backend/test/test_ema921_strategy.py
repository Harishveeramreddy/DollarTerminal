"""9-21 EMA pullback: structure engine + strategy paper/live paths.

Run from repo root:  python3 -m unittest backend.test.test_ema921_strategy
(No broker, DB or network: fake ctx mirrors sandbox/live/backtest ctx.)
"""

import importlib.util
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.strategy.structure_921 import (
    Ema921Engine, Params, detect_swings, ema_series,
)

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "nifty_9_21_ema_pullback", ROOT / "stratagys" / "nifty_9_21_ema_pullback.py")
strategy_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(strategy_mod)
Strategy = strategy_mod.Strategy
IST = timezone(timedelta(hours=5, minutes=30))


def make_bars():
    """Decline -> EMA crossover -> impulse -> EMA-touch pullback -> trigger.

    First 65 bars are the previous session (warm-up); the rest start
    09:15 IST on 2026-12-22 so entry-window timing is realistic.
    """
    closes = [1000 - i * 0.5 for i in range(65)]
    base = closes[-1]
    closes += [base + 6 * i for i in range(1, 11)]
    peak = closes[-1]
    closes += [peak - 4, peak - 8, peak - 11, peak - 2,
               peak + 10, peak + 25, peak + 40]
    day1 = datetime(2026, 12, 21, 9, 15, tzinfo=IST).timestamp()
    day2 = datetime(2026, 12, 22, 9, 15, tzinfo=IST).timestamp()
    bars, prev = [], closes[0]
    for i, close in enumerate(closes):
        ts = day1 + i * 300 if i < 65 else day2 + (i - 65) * 300
        bars.append({"open_ts": ts, "timestamp": ts, "open": prev,
                     "high": max(prev, close) + 3,
                     "low": min(prev, close) - 3,
                     "close": close, "volume": 0})
        prev = close
    return bars


def feed_engine(engine, bars, hhmm=1000, day="2026-12-22"):
    closes = [b["close"] for b in bars]
    e9, e21 = ema_series(closes, 9), ema_series(closes, 21)
    events = []
    for i in range(len(bars)):
        events.extend(engine.on_candle(
            bars[:i + 1], e9[:i + 1], e21[:i + 1], 20.0, hhmm, day))
    return events


class FakeCtx:
    """Mirrors the ctx surface the strategy uses, paper or live flavour."""

    def __init__(self, bars, mode="sandbox", cash=10_000_000.0):
        self.underlying = "NIFTY"
        self.underlying_exchange = "NSE_INDEX"
        self.mode = mode
        self.config = {}
        self._all_bars = bars
        self._closed = []
        self._cash = cash
        self._pos = {}
        self._avg = {}
        self._ltp = {}
        self.orders = []
        self.logs = []
        self.signal_events = []
        self.now_ts = bars[0]["open_ts"]
        self.fills_inline = mode in ("sandbox", "paper", "backtest")
        self._fills = []

    # market data
    def subscribe(self, symbol, exchange):
        pass

    def candles(self, symbol, exchange, interval="5m", days=5):
        return []

    def closed_bars(self, symbol, exchange, interval="5m"):
        return list(self._closed)

    def on_bar(self, tick, interval="5m"):
        # Tick is stamped at bar close; the bar it closes is the last
        # preloaded bar with open_ts < tick ts not yet closed.
        for bar in self._all_bars:
            if bar["open_ts"] < tick["timestamp"] and bar not in self._closed:
                self._closed.append(bar)
                return bar
        return None

    def ema(self, closes, period):
        return ema_series(list(closes), period)

    def atr(self, bars, period=14):
        return [20.0] * len(bars)

    def now_ist(self):
        dt = datetime.fromtimestamp(self.now_ts, IST)
        return {"hour": dt.hour, "minute": dt.minute, "second": dt.second,
                "hhmm": dt.hour * 100 + dt.minute,
                "time": dt.strftime("%H:%M:%S")}

    def ltp(self, symbol, exchange):
        return self._ltp.get(symbol)

    def atm(self, option_type, expiry="current_week"):
        return {"symbol": "NIFTY22DEC261035CE", "exchange": "NFO",
                "option_type": option_type, "strike": 1035, "oi": 1000,
                "ltp": 100.0, "lotsize": 65, "expiry": "22DEC26",
                "expiry_date": "2026-12-29", "atm_strike": 1035,
                "spot": 1038.0, "moneyness": "ATM", "selection": "atm"}

    def nearest_itm(self, option_type, expiry="current_week"):
        pick = self.atm(option_type, expiry)
        pick.update({"strike": 1000, "ltp": 130.0, "moneyness": "ITM"})
        return pick

    def available_cash(self):
        return self._cash

    # orders / positions
    def buy(self, symbol, exchange, qty, product=None):
        self.orders.append(("BUY", symbol, qty))
        if self.fills_inline:
            self._pos[symbol] = self._pos.get(symbol, 0) + qty
            self._avg[symbol] = 100.0
            self._fills.append({"id": "b%d" % len(self._fills),
                                "symbol": symbol, "side": "BUY",
                                "quantity": qty, "fill_price": 100.0})

    def sell(self, symbol, exchange, qty, product=None):
        self.orders.append(("SELL", symbol, qty))
        if self.fills_inline:
            self._pos[symbol] = 0

    def flatten(self, reason="flatten", price=None):
        for symbol, qty in list(self._pos.items()):
            if qty:
                self.orders.append(("FLATTEN", symbol, qty))
                if self.fills_inline:
                    self._pos[symbol] = 0

    def position(self, symbol=None, exchange=None):
        if symbol is None:
            return {s: q for s, q in self._pos.items() if q}
        return self._pos.get(symbol, 0)

    def avg_price(self, symbol, exchange):
        return self._avg.get(symbol)

    def fill_events(self):
        return list(self._fills)

    def pending_orders(self):
        return []

    def log(self, message):
        self.logs.append(str(message))

    def signal_event(self, kind, payload=None, message=""):
        self.signal_events.append(
            {"kind": kind, "payload": payload or {}, "message": message})


def drive(ctx, strategy, bars):
    strategy.on_start(ctx)
    for bar in bars:
        ctx.now_ts = bar["open_ts"] + 300
        strategy.on_tick(ctx, {"symbol": "NIFTY", "exchange": "NSE_INDEX",
                               "ltp": bar["close"],
                               "timestamp": bar["open_ts"] + 300})


class TestStructure(unittest.TestCase):
    def test_swing_confirmed_only_after_right_candles_no_repaint(self):
        bars = make_bars()
        # Peak impulse bar is index 74 (high 1031); swing needs 2 right bars.
        before = detect_swings(bars[:76], 20.0)
        after = detect_swings(bars[:77], 20.0)
        self.assertFalse(any(s.index == 74 for s in before))
        self.assertTrue(any(s.index == 74 and s.kind == "high"
                            and s.confirmed_index == 76 for s in after))

    def test_crossover_arms_pullback_triggers(self):
        engine = Ema921Engine()
        events = feed_engine(engine, make_bars())
        kinds = [e["kind"] for e in events]
        self.assertIn("ema921_armed", kinds)
        self.assertIn("ema921_pullback", kinds)
        trigger = [e for e in events if e["kind"] == "ema921_trigger"]
        self.assertEqual(len(trigger), 1)
        payload = trigger[0]["payload"]
        self.assertTrue(15 <= payload["risk_pts"] <= 40)
        self.assertAlmostEqual(
            payload["target_spot"] - payload["entry_spot"],
            2 * payload["risk_pts"], places=1)

    def test_no_daily_loss_limit_second_trade_allowed(self):
        self.assertFalse(hasattr(Params(), "daily_loss_limit"))
        engine = Ema921Engine()
        engine.trades_today = 1  # one (losing) trade already done today
        events = feed_engine(engine, make_bars())
        self.assertIn("ema921_trigger", [e["kind"] for e in events])

    def test_max_two_trades_per_day(self):
        engine = Ema921Engine()
        engine.trades_today = 2
        events = feed_engine(engine, make_bars())
        self.assertNotIn("ema921_trigger", [e["kind"] for e in events])

    def test_deep_pullback_rejected(self):
        bars = make_bars()
        # Crash the pullback far beyond 65% of impulse / below EMA21.
        for bar in bars[75:78]:
            bar["close"] -= 60
            bar["low"] -= 60
        engine = Ema921Engine()
        events = feed_engine(engine, bars)
        self.assertNotIn("ema921_trigger", [e["kind"] for e in events])

    def _entered_engine(self):
        engine = Ema921Engine()
        events = feed_engine(engine, make_bars()[:80])
        trigger = [e for e in events if e["kind"] == "ema921_trigger"][0]
        engine.confirm_entry(entry_premium=100.0, qty=130, lots=2,
                             ts=trigger["payload"]["ts"], symbol="X")
        return engine, trigger["payload"]

    def test_breakeven_then_exit_at_entry(self):
        engine, plan = self._entered_engine()
        ts = plan["ts"] + 300
        events = engine.on_tick(plan["breakeven_spot"] + 1, 115.0, ts, 1100)
        self.assertIn("ema921_breakeven", [e["kind"] for e in events])
        events = engine.on_tick(plan["entry_spot"], 95.0, ts + 300, 1105)
        self.assertEqual(events[0]["payload"]["reason"], "breakeven")

    def test_stop_loss_before_target_and_premium_stop(self):
        engine, plan = self._entered_engine()
        events = engine.on_tick(plan["sl_spot"] - 1, 60.0,
                                plan["ts"] + 300, 1100)
        self.assertEqual(events[0]["payload"]["reason"], "stop_loss")
        engine, plan = self._entered_engine()
        # Spot fine, premium collapses past premium stop (0.75R pts).
        events = engine.on_tick(plan["entry_spot"] + 5,
                                100.0 - plan["risk_pts"], plan["ts"] + 300, 1100)
        self.assertEqual(events[0]["payload"]["reason"], "premium_stop")

    def test_target_and_time_stop(self):
        engine, plan = self._entered_engine()
        events = engine.on_tick(plan["target_spot"] + 1, 150.0,
                                plan["ts"] + 300, 1100)
        self.assertEqual(events[0]["payload"]["reason"], "target")
        engine, plan = self._entered_engine()
        events = engine.on_tick(plan["entry_spot"] + 5, 105.0,
                                plan["ts"] + 3601, 1130)
        self.assertEqual(events[0]["payload"]["reason"], "time_stop")


class TestStrategyPaths(unittest.TestCase):
    def test_paper_fill_80pct_sizing_capped_at_paper_capital(self):
        bars = make_bars()
        ctx = FakeCtx(bars, mode="sandbox", cash=10_000_000.0)
        strategy = Strategy()
        drive(ctx, strategy, bars[:80])
        # 80% of Rs 20,000 paper capital / (100 x 65) = 2 lots = 130 qty,
        # even though sandbox ledger holds Rs 1 crore.
        self.assertIn(("BUY", "NIFTY22DEC261035CE", 130), ctx.orders)
        self.assertEqual(strategy.phase, "FULL")
        kinds = [e["kind"] for e in ctx.signal_events]
        for expected in ("ema921_armed", "ema921_pullback",
                         "ema921_trigger", "ema921_entry"):
            self.assertIn(expected, kinds)

    def test_paper_exit_logs_net_pnl_after_charges_slippage(self):
        bars = make_bars()
        ctx = FakeCtx(bars, mode="sandbox")
        strategy = Strategy()
        drive(ctx, strategy, bars[:80])
        ctx._ltp["NIFTY22DEC261035CE"] = 150.0
        ctx.now_ts = bars[80]["open_ts"] + 300
        strategy.on_tick(ctx, {"symbol": "NIFTY", "exchange": "NSE_INDEX",
                               "ltp": 1200.0, "timestamp": ctx.now_ts})
        pnl = [e for e in ctx.signal_events
               if e["kind"] == "ema921_paper_pnl"]
        self.assertTrue(pnl)
        payload = pnl[0]["payload"]
        self.assertLess(payload["net_pnl"], payload["gross_pnl"])
        self.assertGreater(payload["charges"], 0)
        self.assertGreater(payload["slippage"], 0)

    def test_live_pending_fill_resolution(self):
        bars = make_bars()
        ctx = FakeCtx(bars, mode="live", cash=20000.0)
        strategy = Strategy()
        drive(ctx, strategy, bars[:80])
        self.assertEqual(strategy.phase, "PENDING_FILL")
        self.assertEqual(ctx.position("NIFTY22DEC261035CE", "NFO"), 0)
        # Next tick: defer window passes, still no fill -> stays pending
        # only while order pending; fake has no pending order, so the
        # following tick resolves as not filled. Simulate fill instead:
        ctx._pos["NIFTY22DEC261035CE"] = 130
        ctx._avg["NIFTY22DEC261035CE"] = 101.0
        ctx.now_ts = bars[80]["open_ts"] + 300
        strategy.on_tick(ctx, {"symbol": "NIFTY", "exchange": "NSE_INDEX",
                               "ltp": bars[80]["close"],
                               "timestamp": ctx.now_ts})
        self.assertEqual(strategy.phase, "FULL")
        self.assertEqual(strategy.entry_px, 101.0)
        # SL tick -> flatten submitted, pending exit until flat.
        ctx._ltp["NIFTY22DEC261035CE"] = 70.0
        ctx.now_ts += 60
        strategy.on_tick(ctx, {"symbol": "NIFTY", "exchange": "NSE_INDEX",
                               "ltp": 900.0, "timestamp": ctx.now_ts})
        self.assertEqual(strategy.phase, "PENDING_EXIT")
        ctx._pos["NIFTY22DEC261035CE"] = 0
        ctx.now_ts += 60
        strategy.on_tick(ctx, {"symbol": "NIFTY", "exchange": "NSE_INDEX",
                               "ltp": 900.0, "timestamp": ctx.now_ts})
        self.assertIsNone(strategy.phase)

    def test_backtest_mode_same_script_produces_trade(self):
        # Backtest ctx has fills_inline=True like paper; same Strategy
        # class must produce the same entry (no parallel logic).
        bars = make_bars()
        ctx = FakeCtx(bars, mode="backtest", cash=20000.0)
        strategy = Strategy()
        drive(ctx, strategy, bars[:80])
        self.assertIn(("BUY", "NIFTY22DEC261035CE", 130), ctx.orders)
        self.assertEqual(strategy.engine.trades_today, 1)


if __name__ == "__main__":
    unittest.main()
