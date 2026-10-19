"""Entry, exit, and risk gates for the NIFTY 5/8/21 strategy."""

import importlib.util
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "stratagys" / "nifty_5_8_21_5min_80_20.py"
spec = importlib.util.spec_from_file_location("nifty_5_8_21_strategy", MODULE_PATH)
strategy_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(strategy_mod)

Strategy = strategy_mod.Strategy
IST = strategy_mod.IST


def _snap(**overrides):
    base = {
        "hhmm": 1000,
        "bar_hhmm": 1000,
        "has_position": False,
        "pending_order": False,
        "day_loss_hit": False,
        "trades_today": 0,
        "loss_streak_blocked": False,
        "sl_cooldown": False,
        "opening_range_ready": True,
        "opening_range_high": 100.0,
        "opening_range_low": 90.0,
        "open": 105.0,
        "high": 112.0,
        "low": 104.0,
        "close": 110.0,
        "ema5": 108.0,
        "ema8": 106.0,
        "ema21": 100.0,
        "ema5_prev": 107.0,
        "ema8_prev": 105.0,
        "ema21_prev": 99.0,
        "cross_side": "CE",
        "cross_age": 0,
        "atr": 10.0,
        "adx": 25.0,
        "bar_index": 100,
        "vwap": 104.0,
        "signal_key": "NIFTY|1000|%s",
        "setup_key": "NIFTY|900|%s",
    }
    base.update(overrides)
    return base


def _pe(**overrides):
    base = dict(
        open=100.0,
        high=101.0,
        low=90.0,
        close=92.0,
        opening_range_high=120.0,
        opening_range_low=95.0,
        ema5=94.0,
        ema8=97.0,
        ema21=103.0,
        ema5_prev=95.0,
        ema8_prev=98.0,
        ema21_prev=104.0,
        cross_side="PE",
        vwap=96.0,
    )
    base.update(overrides)
    return _snap(**base)


class _Ctx:
    fills_inline = True

    def __init__(self):
        self.orders = []
        self.logs = []
        self.pos = {}
        self.prices = {}
        self.avg = {}
        self.fills = []
        self.cash = 5_000_000.0
        self.pick = {
            "symbol": "NIFTY26OCT24000CE",
            "exchange": "NFO",
            "strike": 24000,
            "ltp": 100.0,
            "bid": 99.5,
            "ask": 100.5,
        }
        self.buy_px = 100.0
        self.sell_px = 100.0
        self.underlying = "NIFTY"

    def log(self, message):
        self.logs.append(str(message))

    def position(self, symbol=None, exchange=None):
        if symbol is None:
            return {}
        return int(self.pos.get((exchange, symbol), 0))

    def ltp(self, symbol, exchange):
        return self.prices.get((exchange, symbol))

    def avg_price(self, symbol, exchange):
        return self.avg.get((exchange, symbol))

    def available_cash(self):
        return self.cash

    def nearest_itm(self, option_type, expiry=None, strike_count=None):
        return dict(self.pick)

    def subscribe(self, symbol, exchange):
        return None

    def flatten(self):
        return None

    def fill_events(self):
        return list(self.fills)

    def pending_orders(self):
        return []

    def _fill(self, action, symbol, exchange, qty, price):
        key = (exchange, symbol)
        self.orders.append((action, symbol, exchange, qty))
        prev = int(self.pos.get(key, 0))
        if action == "BUY":
            prev_avg = float(self.avg.get(key) or 0.0)
            new_qty = prev + qty
            self.avg[key] = price if prev <= 0 else ((prev_avg * prev) + price * qty) / new_qty
            self.pos[key] = new_qty
        else:
            sold = min(qty, prev)
            self.pos[key] = prev - sold
            if self.pos[key] <= 0:
                self.pos[key] = 0
                self.avg.pop(key, None)
        self.fills.append({
            "id": "%s-%d" % (action, len(self.fills) + 1),
            "symbol": symbol,
            "exchange": exchange,
            "side": action,
            "quantity": qty if action == "BUY" else min(qty, prev if action == "SELL" else qty),
            "fill_price": price,
            "status": "complete",
        })

    def buy(self, symbol, exchange, qty, product=None):
        self._fill("BUY", symbol, exchange, qty, self.buy_px)

    def sell(self, symbol, exchange, qty, product=None):
        self._fill("SELL", symbol, exchange, qty, self.sell_px)


def _armed(strategy):
    strategy._now = {"hour": 10, "minute": 0, "second": 0, "hhmm": 1000, "time": "10:00:00"}
    strategy._day = date(2026, 10, 19)
    strategy.side = "CE"
    strategy.phase = "FULL"
    strategy.entry_px = 100.0
    strategy.opt = {"symbol": "NIFTY26OCT24000CE", "exchange": "NFO", "strike": 24000}
    return strategy


def test_0915_bullish_crossover_does_not_trade():
    result = Strategy().decide(_snap(hhmm=915, bar_hhmm=915))
    assert result["side"] is None
    assert result["blocked"] == "session_time"


def test_0920_bearish_crossover_does_not_trade():
    result = Strategy().decide(_pe(hhmm=920, bar_hhmm=920))
    assert result["side"] is None
    assert result["blocked"] == "session_time"


def test_opening_range_is_a_bonus_not_a_hard_block():
    result = Strategy().decide(_snap(close=99.0, open=98.0, high=100.0, low=97.0, vwap=97.0))
    assert result["checks"]["opening_range_break"] is False
    assert result["side"] == "CE"
    assert result["mode"] == "crossover"


def test_full_bullish_setup_buys_ce():
    result = Strategy().decide(_snap())
    assert result["side"] == "CE"
    assert result["mode"] == "crossover"


def test_full_bearish_setup_buys_pe():
    result = Strategy().decide(_pe())
    assert result["side"] == "PE"
    assert result["mode"] == "crossover"


def test_tiny_ema_gap_loses_separation_point():
    result = Strategy().decide(_snap(
        ema5=100.20, ema8=100.10, ema21=100.00,
        ema5_prev=100.10, ema8_prev=100.05, ema21_prev=99.90,
        close=100.30, open=100.15, high=100.40, low=100.10,
        vwap=100.0, opening_range_high=100.0,
    ))
    assert result["checks"]["ema_separation"] is False
    assert result["side"] == "CE"


def test_flat_ema21_does_not_block():
    result = Strategy().decide(_snap(ema21=100.0, ema21_prev=100.0))
    assert result["checks"]["ema_slope"] is True
    assert result["side"] == "CE"


def test_vwap_is_a_score_point_not_a_hard_block():
    result = Strategy().decide(_snap(close=103.0, open=101.0, high=104.0, low=100.5, vwap=104.0))
    assert result["checks"]["vwap"] is False
    assert result["side"] == "CE"


def test_moderate_candle_can_still_qualify():
    result = Strategy().decide(_snap(open=109.8, close=110.0, high=115.0, low=100.0))
    assert result["checks"]["candle_strength"] is True
    assert result["side"] == "CE"


def test_extension_blocks_chase():
    result = Strategy().decide(_snap(close=120.0, open=112.0, high=121.0, low=111.0))
    assert result["side"] is None
    assert result["checks"]["extension"] is False
    assert result["checks"]["extension_ok"] is False
    text = Strategy()._format_rejection(result)
    assert "extension_ratio=" in text
    assert "1.00" in text


def test_stop_loss_arms_cooldown():
    strategy = _armed(Strategy())
    ctx = _Ctx()
    ctx.pos[("NFO", strategy.opt["symbol"])] = 390
    ctx.prices[("NFO", strategy.opt["symbol"])] = 89.0
    ctx.sell_px = 89.0
    assert strategy._exit_stop_loss(ctx) is True
    assert strategy.phase is None
    assert strategy.consecutive_losses == 1
    assert strategy._sl_blocked() is True
    assert ("SELL", strategy.opt["symbol"], "NFO", 390) in ctx.orders


def test_target_sells_half_and_keeps_runner():
    strategy = _armed(Strategy())
    ctx = _Ctx()
    symbol = strategy.opt["symbol"]
    ctx.pos[("NFO", symbol)] = 260
    ctx.prices[("NFO", symbol)] = 115.0
    ctx.sell_px = 115.0
    assert strategy._exit_points_target(ctx) is True
    assert ("SELL", symbol, "NFO", 130) in ctx.orders
    assert strategy.phase == "RUNNER"
    assert ctx.pos[("NFO", symbol)] == 130


def test_runner_stop_moves_to_breakeven():
    strategy = _armed(Strategy())
    strategy.phase = "RUNNER"
    ctx = _Ctx()
    symbol = strategy.opt["symbol"]
    ctx.pos[("NFO", symbol)] = 130
    ctx.prices[("NFO", symbol)] = 100.0
    ctx.sell_px = 100.0
    assert strategy._exit_breakeven(ctx) is True
    assert ("SELL", symbol, "NFO", 130) in ctx.orders
    assert strategy.phase is None


def test_runner_needs_close_beyond_ema8():
    strategy = Strategy()
    assert strategy.runner_exit_signal("CE", 105.0, 99.0, 100.0, 106.0, 98.0) is False
    assert strategy.runner_exit_signal("CE", 99.0, 98.0, 100.0, 106.0, 98.0) is True
    assert strategy.runner_exit_signal("PE", 95.0, 101.0, 100.0, 96.0, 94.0) is False
    assert strategy.runner_exit_signal("PE", 101.0, 102.0, 100.0, 96.0, 94.0) is True
    strategy.RUNNER_TRAILING_MODE = "PREVIOUS_CANDLE"
    assert strategy.runner_exit_signal("CE", 97.0, 108.0, 106.0, 110.0, 98.0) is True
    assert strategy.runner_exit_signal("CE", 99.0, 108.0, 106.0, 110.0, 98.0) is False


def test_two_stop_losses_arm_30_minute_streak_cooldown():
    strategy = _armed(Strategy())
    strategy._note_stop_loss()
    strategy._note_stop_loss()
    assert strategy.consecutive_losses == 2
    assert strategy._streak_blocked() is True
    strategy._now = {"hour": 10, "minute": 25, "second": 0, "hhmm": 1025, "time": "10:25:00"}
    assert strategy._sl_blocked() is False
    assert strategy._streak_blocked() is True
    strategy._now = {"hour": 10, "minute": 31, "second": 0, "hhmm": 1031, "time": "10:31:00"}
    assert strategy._streak_blocked() is False


def test_profitable_close_resets_loss_streak():
    strategy = _armed(Strategy())
    strategy.consecutive_losses = 2
    strategy.trade_realized = 25.0
    strategy._note_trade_closed("runner")
    assert strategy.consecutive_losses == 0


def test_third_trade_is_blocked():
    result = Strategy().decide(_snap(trades_today=3))
    assert result["side"] is None
    assert result["blocked"] == "max_trades"


def test_daily_loss_limit_blocks_new_entries():
    strategy = Strategy()
    strategy.day_start_capital = 100000.0
    strategy.day_realized = -2000.0
    assert strategy._day_loss_hit() is True
    result = strategy.decide(_snap(day_loss_hit=True))
    assert result["side"] is None
    assert result["blocked"] == "daily_loss_limit"


def test_duplicate_entry_places_one_order():
    strategy = Strategy()
    ctx = _Ctx()
    ctx.cash = 12000.0
    strategy._enter(ctx, "CE")
    strategy._enter(ctx, "CE")
    buys = [row for row in ctx.orders if row[0] == "BUY"]
    assert len(buys) == 1
    assert strategy.trades_today == 1
    assert strategy.entry_px == 100.0


def test_same_signal_key_is_not_reused():
    strategy = Strategy()
    snap = _snap()
    strategy.used_signals.add(snap["signal_key"] % "CE")
    result = strategy.decide(snap)
    assert result["side"] is None
    assert result["checks"]["ema_crossover"] is False


def test_opening_range_uses_only_0915_to_0930_candles():
    day = date(2026, 10, 19)

    def stamp(hour, minute):
        return datetime(2026, 10, 19, hour, minute, tzinfo=IST).timestamp()

    bars = [
        {"open_ts": stamp(9, 15), "high": 101, "low": 99},
        {"open_ts": stamp(9, 20), "high": 103, "low": 98},
        {"open_ts": stamp(9, 25), "high": 102, "low": 100},
        {"open_ts": stamp(9, 30), "high": 110, "low": 90},
    ]
    assert strategy_mod.opening_range_levels(bars, 915, 930, day) == (103, 98)


def test_disabled_slope_filter_allows_flat_ema21():
    strategy = Strategy()
    strategy.ENABLE_EMA_SLOPE_FILTER = False
    assert strategy.decide(_snap(ema21=100.0, ema21_prev=100.0))["side"] == "CE"


def _pe_continuation(**overrides):
    base = dict(
        cross_side=None,
        cross_age=None,
        adx=24.0,
        open=96.0,
        high=97.2,
        low=91.0,
        close=92.0,
        prev_low=93.0,
        opening_range_low=90.0,
    )
    base.update(overrides)
    return _pe(**base)


def test_crossover_stays_valid_through_four_bars():
    result = Strategy().decide(_snap(cross_age=4))
    assert result["side"] == "CE"
    assert result["mode"] == "crossover"


def test_expired_crossover_can_enter_as_continuation():
    result = Strategy().decide(_snap(cross_age=6, prev_high=109.0))
    assert result["side"] == "CE"
    assert result["mode"] == "continuation"
    text = Strategy()._format_report(_snap(cross_age=6, prev_high=109.0), result)
    assert "CONTINUATION ENTRY APPROVED" in text
    assert "no fresh EMA5/EMA8 crossover inside 2 bars" not in text


def test_crossover_does_not_require_a_breakout_trigger():
    result = Strategy().decide(_snap(low=109.0, open=109.2, close=110.0, high=112.0))
    assert result["checks"]["continuation_trigger"] is False
    assert result["side"] == "CE"
    assert result["mode"] == "crossover"


def test_pe_continuation_breakout_without_fresh_cross():
    result = Strategy().decide(_pe_continuation())
    assert result["side"] == "PE"
    assert result["mode"] == "continuation"
    assert result["score"] >= 7
    assert result["checks"]["opening_range_break"] is False


def test_pe_pullback_rejection_is_a_continuation_trigger():
    result = Strategy().decide(_pe(
        cross_side=None,
        cross_age=None,
        adx=22.0,
        open=96.0,
        close=93.0,
        high=97.0,
        low=92.5,
        prev_low=92.0,
        opening_range_low=90.0,
    ))
    assert result["trigger_kind"] == "pullback"
    assert result["side"] == "PE"
    assert result["mode"] == "continuation"


def test_overextended_continuation_waits_for_pullback():
    result = Strategy().decide(_pe(
        cross_side=None,
        cross_age=None,
        adx=28.0,
        open=90.0,
        close=80.0,
        high=91.0,
        low=79.0,
        prev_low=85.0,
        vwap=100.0,
    ))
    assert result["side"] is None
    text = Strategy()._format_rejection(result)
    assert "extension_ratio=" in text
    assert "extension_limit=1.00" in text
    assert "wait for a pullback" in text


def test_choppy_adx_blocks_continuation():
    result = Strategy().decide(_pe_continuation(adx=14.0))
    assert result["side"] is None
    text = Strategy()._format_rejection(result)
    assert "score=" in text
    assert "ADX" in text
    assert "choppy" in text
    assert "missing:" in text


def test_two_continuations_then_cooldown_blocks_the_third():
    strategy = Strategy()
    first = strategy.decide(_pe_continuation(bar_index=10, signal_key="NIFTY|a|%s"))
    assert first["side"] == "PE"
    assert first["mode"] == "continuation"
    cooled = strategy.decide(_pe_continuation(bar_index=11, signal_key="NIFTY|b|%s"))
    assert cooled["side"] is None
    assert "cooldown" in strategy._format_rejection(cooled)
    second = strategy.decide(_pe_continuation(bar_index=12, signal_key="NIFTY|c|%s"))
    assert second["side"] == "PE"
    assert second["mode"] == "continuation"
    third = strategy.decide(_pe_continuation(bar_index=14, signal_key="NIFTY|d|%s"))
    assert third["side"] is None
    assert "continuation_entries=2/2" in strategy._format_rejection(third)


def test_trend_change_resets_continuation_count():
    strategy = Strategy()
    assert strategy.decide(_pe_continuation(bar_index=10, signal_key="NIFTY|a|%s"))["side"] == "PE"
    assert strategy.decide(_snap(bar_index=20, signal_key="NIFTY|b|%s"))["side"] == "CE"
    again = strategy.decide(_pe_continuation(bar_index=30, signal_key="NIFTY|c|%s"))
    assert again["side"] == "PE"
    assert again["mode"] == "continuation"


def test_rejection_explains_a_missing_trend():
    result = Strategy().decide(_snap(
        cross_side=None,
        cross_age=None,
        ema5=100.0,
        ema8=100.0,
        ema21=100.0,
        ema5_prev=100.0,
        ema8_prev=100.0,
        ema21_prev=100.0,
        adx=12.0,
        close=100.0,
        open=100.2,
    ))
    assert result["side"] is None
    text = Strategy()._format_rejection(result)
    assert "no bullish trend" in text
    assert "EMA5=" in text
    assert "EMA8=" in text
    assert "EMA21=" in text
    assert text != "SETUP rejected: no fresh EMA5/EMA8 crossover inside 2 bars"
