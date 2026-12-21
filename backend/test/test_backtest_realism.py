"""Backtest realism: no look-ahead, next-open fills, charges/slippage,
ATM-from-spot, pessimistic intrabar SL/target, legacy gross mode.

Run with pytest or unittest. Heavy service deps (sqlalchemy/talib) are
stubbed only when the real import fails, so this also runs in a bare
environment; the fake hub never touches a broker or DB.
"""

from __future__ import annotations

import pathlib
import sys
import types
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

IST = timezone(timedelta(hours=5, minutes=30))
DAY = date(2026, 12, 22)  # Tuesday (weekly expiry day)
NEXT_DAY = date(2026, 12, 23)


def _install_stubs() -> None:
    def mod(name: str, **attrs) -> None:
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m

    mod("backend.services.history_service",
        get_history_with_auth=lambda **kw: (False, {}, None))
    mod("backend.services.market_data_service",
        _run_query=lambda *a, **kw: [], get_expiry_dates=lambda *a, **kw: [])
    mod("backend.services.option_symbol_service",
        _format_strike=lambda s: str(int(s)) if float(s) == int(s) else str(s),
        _lookup_option_in_db=lambda *a, **kw: None,
        _option_exchange_for=lambda e: "NFO",
        get_option_symbol=lambda *a, **kw: (False, {}, 404))
    mod("backend.services.option_chain_service",
        get_option_chain=lambda *a, **kw: (False, {}, 404))
    mod("backend.strategy.python_runner",
        validate_source=lambda s: None,
        _compile_strategy_class=lambda s: object,
        parse_script_meta=lambda s: {},
        hhmm_from_time=lambda v: None)

    class _IndicatorMixin:
        pass

    mod("backend.strategy.talib_indicators", IndicatorMixin=_IndicatorMixin)


try:
    from backend.strategy import backtest as bt
except Exception:  # bare env: no sqlalchemy/talib/etc.
    for name in [n for n in list(sys.modules) if n.startswith("backend.")]:
        del sys.modules[name]
    _install_stubs()
    from backend.strategy import backtest as bt


def ts(day: date, hh: int, mm: int) -> int:
    return int(datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST).timestamp())


def bar(day: date, hh: int, mm: int, o: float, h: float, l: float, c: float) -> dict:
    open_ts = ts(day, hh, mm)
    return {"timestamp": open_ts, "open_ts": open_ts, "open": o, "high": h,
            "low": l, "close": c, "volume": 1000, "oi": 5000}


OPT = "NIFTY22DEC2625000CE"
FUT = "NIFTY29DEC26FUT"


class FakeHub:
    def __init__(self, series: dict) -> None:
        self.series = {k: sorted(v, key=lambda b: b["open_ts"]) for k, v in series.items()}
        self.fetches = 0
        self.missing: list = []

    def bars(self, symbol, exchange, interval, start, end):
        return list(self.series.get((symbol.upper(), exchange.upper(), interval), []))


def make_ctx(hub: FakeHub, now_ts: float, **overrides) -> bt.BacktestContext:
    kwargs = dict(
        underlying="NIFTY", underlying_exchange="NSE_INDEX", product="MIS",
        mode="backtest", hub=hub, interval="5m",
        range_start=date(2026, 12, 1), range_end=date(2026, 12, 31),
        cash=20000.0, starting_cash=20000.0,
        fut={"symbol": FUT, "exchange": "NFO", "lotsize": 65,
             "expiry_compact": "29DEC26"},
        opt_exchange="NFO", strike_step=50, now_ts=float(now_ts),
        entry_start_hhmm=930, entry_cutoff_hhmm=1430, square_off_hhmm=1515,
    )
    kwargs.update(overrides)
    return bt.BacktestContext(**kwargs)


def option_series() -> list:
    return [
        bar(DAY, 9, 30, 100.0, 103.0, 99.0, 101.0),
        bar(DAY, 9, 35, 102.0, 106.0, 101.0, 105.0),
        bar(DAY, 9, 40, 110.0, 112.0, 108.0, 111.0),
        bar(DAY, 15, 25, 90.0, 92.0, 88.0, 91.0),
        bar(NEXT_DAY, 9, 15, 50.0, 55.0, 48.0, 52.0),
    ]


class BacktestRealismTest(unittest.TestCase):
    def setUp(self) -> None:
        # Never hit the symbol-master DB from tests.
        self._orig_universe = bt._options_in_master
        bt._options_in_master = lambda *a, **kw: []

    def tearDown(self) -> None:
        bt._options_in_master = self._orig_universe

    def test_last_close_no_lookahead_inside_bar(self) -> None:
        hub = FakeHub({(OPT, "NFO", "5m"): option_series()})
        # 09:37 is inside the 09:35 bar (close 105): only 09:30 bar closed.
        ctx = make_ctx(hub, ts(DAY, 9, 37))
        self.assertEqual(ctx._last_close(OPT, "NFO", "5m", ctx.now_ts), 101.0)
        self.assertEqual(ctx.ltp(OPT, "NFO"), 101.0)
        # At the 09:35 bar's close (09:40) its close becomes visible.
        ctx.now_ts = float(ts(DAY, 9, 40))
        self.assertEqual(ctx._last_close(OPT, "NFO", "5m", ctx.now_ts), 105.0)

    def test_spot_candles_closed_only_and_on_bar_close_tick(self) -> None:
        spot = [
            bar(DAY, 9, 15, 25000, 25040, 24990, 25030),
            bar(DAY, 9, 20, 25030, 25060, 25010, 25024),
            bar(DAY, 9, 25, 25024, 25100, 25020, 25090),
        ]
        hub = FakeHub({("NIFTY", "NSE_INDEX", "5m"): spot})
        # now = close of the 09:20 bar; 09:25 bar must not be visible.
        ctx = make_ctx(hub, ts(DAY, 9, 25))
        candles = ctx.candles("NIFTY", "NSE_INDEX", "5m")
        self.assertEqual([c["close"] for c in candles], [25030, 25024])
        closed = ctx.on_bar(
            {"symbol": "NIFTY", "exchange": "NSE_INDEX",
             "ltp": 25024, "timestamp": ts(DAY, 9, 25)}, "5m")
        self.assertIsNotNone(closed)
        self.assertEqual(closed["open_ts"], ts(DAY, 9, 20))
        self.assertEqual(closed["high"], 25060)  # real OHLC at close
        # No duplicate in closed_bars (candles() already seeded it).
        self.assertEqual(len(ctx.closed_bars("NIFTY", "NSE_INDEX", "5m")), 2)

    def test_fill_next_open_with_slippage_and_charges(self) -> None:
        hub = FakeHub({(OPT, "NFO", "5m"): option_series()})
        # Signal on the 09:30 bar close (now=09:35): fill at 09:35 open 102,
        # adverse +1.0 slippage +0.5 half-spread = 103.50. Never 101/100.
        ctx = make_ctx(hub, ts(DAY, 9, 35))
        ctx.buy(OPT, "NFO", 65)
        self.assertEqual(ctx.position(OPT, "NFO"), 65)
        fill = ctx.fill_events()[-1]
        self.assertEqual(fill["timestamp"], ts(DAY, 9, 35))
        self.assertEqual(fill["raw_price"], 102.0)
        self.assertEqual(fill["fill_price"], 103.50)
        self.assertGreater(fill["charges"], 0)
        self.assertAlmostEqual(
            ctx.cash, 20000.0 - 103.50 * 65 - fill["charges"], places=2)

        # Exit signal on 09:35 bar close (now=09:40): fill 09:40 open 110
        # adverse -1.5 = 108.50.
        ctx.now_ts = float(ts(DAY, 9, 40))
        ctx.sell(OPT, "NFO", 65)
        self.assertEqual(ctx.position(OPT, "NFO"), 0)
        self.assertEqual(len(ctx.trades), 1)
        trade = ctx.trades[0]
        self.assertEqual(trade["exit_price"], 108.50)
        self.assertAlmostEqual(trade["gross_pnl"], (108.50 - 103.50) * 65, places=2)
        self.assertGreater(trade["charges"], 0)
        self.assertLess(trade["pnl"], trade["gross_pnl"])  # net < gross
        self.assertAlmostEqual(ctx.cash, 20000.0 + trade["pnl"], places=2)
        summary = bt._summarize(ctx)
        self.assertTrue(summary["realistic"])
        self.assertAlmostEqual(summary["total_charges"], trade["charges"], places=2)

    def test_legacy_gross_mode(self) -> None:
        hub = FakeHub({(OPT, "NFO", "5m"): option_series()})
        ctx = make_ctx(hub, ts(DAY, 9, 35), realistic=False)
        ctx.buy(OPT, "NFO", 65)
        fill = ctx.fill_events()[-1]
        self.assertEqual(fill["fill_price"], 102.0)  # raw next open
        self.assertEqual(fill["charges"], 0.0)
        ctx.now_ts = float(ts(DAY, 9, 40))
        ctx.sell(OPT, "NFO", 65)
        trade = ctx.trades[0]
        self.assertEqual(trade["charges"], 0.0)
        self.assertAlmostEqual(trade["pnl"], (110.0 - 102.0) * 65, places=2)
        self.assertAlmostEqual(trade["pnl"], trade["gross_pnl"], places=2)

    def test_no_overnight_fill_and_flatten_last_close_fallback(self) -> None:
        hub = FakeHub({(OPT, "NFO", "5m"): option_series()})
        # Buy signal after the last bar: next open is tomorrow -> no fill.
        ctx = make_ctx(hub, ts(DAY, 15, 30))
        ctx._fill("BUY", OPT, "NFO", 65)  # bypass entry-window check
        self.assertEqual(ctx.position(OPT, "NFO"), 0)
        self.assertEqual(ctx.skips[-1]["reason"], "no_next_bar")

        # Forced flatten after the last bar fills at the last closed close
        # (91 adverse -1.5 = 89.50), never tomorrow's open.
        ctx2 = make_ctx(hub, ts(DAY, 9, 35))
        ctx2.buy(OPT, "NFO", 65)
        ctx2.now_ts = float(ts(DAY, 15, 30))
        ctx2.flatten(reason="square_off")
        self.assertEqual(ctx2.position(OPT, "NFO"), 0)
        self.assertEqual(ctx2.trades[-1]["exit_price"], 89.50)
        self.assertIn("last close", ctx2.trades[-1]["exit_reason"])

    def test_intrabar_sl_first_pessimistic(self) -> None:
        both = {"high": 120.0, "low": 80.0}
        self.assertEqual(bt.resolve_intrabar(both, 90.0, 110.0, "long"), "sl")
        self.assertEqual(bt.resolve_intrabar(both, 70.0, 110.0, "long"), "target")
        self.assertEqual(bt.resolve_intrabar(both, 90.0, 130.0, "long"), "sl")
        self.assertIsNone(bt.resolve_intrabar(both, 70.0, 130.0, "long"))
        self.assertEqual(bt.resolve_intrabar(both, 110.0, 90.0, "short"), "sl")

        hub = FakeHub({(OPT, "NFO", "5m"): option_series()})
        ctx = make_ctx(hub, ts(DAY, 9, 35))  # last closed: 09:30 bar 99-103
        self.assertEqual(ctx.intrabar_exit(OPT, "NFO", 100.0, 102.0), "sl")

    def test_atm_strike_from_spot_close(self) -> None:
        hub = FakeHub({
            ("NIFTY", "NSE_INDEX", "5m"): [
                bar(DAY, 9, 30, 25010, 25040, 24995, 25024)],
            (FUT, "NFO", "5m"): [
                bar(DAY, 9, 30, 25090, 25120, 25080, 25100)],
            (OPT, "NFO", "5m"): option_series(),
        })
        ctx = make_ctx(hub, ts(DAY, 9, 35))
        pick = ctx.atm("CE", expiry="current_week")
        self.assertIsNotNone(pick)
        # Spot 25024 -> ATM 25000 (futures 25100 would give 25100).
        self.assertEqual(pick["strike"], 25000)
        self.assertEqual(pick["symbol"], OPT)
        self.assertEqual(pick["lotsize"], 65)
        self.assertEqual(pick["ltp"], 101.0)
        self.assertEqual(pick["ref_basis"], "spot")
        self.assertEqual(pick["moneyness"], "ATM")
        self.assertEqual(pick["expiry_date"], "2026-12-22")

    def test_signal_event_and_realistic_sizing(self) -> None:
        hub = FakeHub({(OPT, "NFO", "5m"): option_series()})
        ctx = make_ctx(hub, ts(DAY, 9, 35))
        ctx.signal_event("ema921_trigger", {"direction": "LONG"}, "trigger msg")
        ctx.signal_event("ema921_exit", {"reason": "sl"})
        self.assertEqual(len(ctx.signal_events), 2)
        self.assertEqual(ctx.signal_events[0]["kind"], "ema921_trigger")
        self.assertEqual(ctx.signal_events[0]["ts"], ts(DAY, 9, 35))

        realistic = ctx.size_lots(100.0, 65, 0.8)
        legacy = make_ctx(hub, ts(DAY, 9, 35), realistic=False).size_lots(100.0, 65, 0.8)
        self.assertGreater(realistic["effective_premium"], 100.0)
        self.assertLessEqual(realistic["lots"], legacy["lots"])

    def test_config_params_and_lot_fallback(self) -> None:
        self.assertTrue(bt._backtest_params(None)["realistic"])
        self.assertTrue(bt._backtest_params({})["realistic"])
        off = bt._backtest_params({"backtest": {"realistic": False, "slippage_pts": 2}})
        self.assertFalse(off["realistic"])
        self.assertEqual(off["slippage_pts"], 2.0)
        bad = bt._backtest_params({"backtest": {"slippage_pts": "x", "spread_pts": -1}})
        self.assertEqual(bad["slippage_pts"], bt._COST_DEFAULTS["slippage_pts"])
        self.assertEqual(bad["spread_pts"], 0.0)
        self.assertEqual(bt._LOT_FALLBACK["NIFTY"], 65)


if __name__ == "__main__":
    unittest.main()
