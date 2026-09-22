"""TA-Lib wiring for Python strategies."""

from backend.strategy import python_runner, talib_indicators
from backend.strategy.talib_indicators import IndicatorMixin


class _Ctx(IndicatorMixin):
    pass


def test_ema_uses_talib_alignment():
    values = [float(i) for i in range(1, 21)]
    out = talib_indicators.ema(values, 5)
    assert len(out) == 20
    assert out[:4] == [None, None, None, None]
    assert out[4] is not None
    import talib
    import numpy as np
    raw = talib.EMA(np.asarray(values, dtype=float), timeperiod=5)
    assert abs(out[-1] - float(raw[-1])) < 1e-9


def test_ctx_talib_rsi_and_atr_from_bars():
    ctx = _Ctx()
    closes = [100.0 + i * 0.5 for i in range(40)]
    rsi = ctx.rsi(closes, 14)
    assert len(rsi) == 40
    assert rsi[-1] is not None
    bars = [
        {"open": c, "high": c + 1, "low": c - 1, "close": c, "volume": 1000}
        for c in closes
    ]
    atr = ctx.atr(bars, 14)
    assert len(atr) == 40
    assert atr[-1] is not None
    via_proxy = ctx.talib.ATR(bars, timeperiod=14)
    assert abs(atr[-1] - via_proxy[-1]) < 1e-9


def test_parse_script_overlays_from_ctx_calls():
    src = '''
class Strategy:
    INTERVAL = "5m"
    EMA_FAST = 5
    EMA_SLOW = 9
    RSI_PERIOD = 14

    def on_tick(self, ctx, tick):
        closes = [b["close"] for b in bars]
        ema5 = ctx.ema(closes, self.EMA_FAST)
        ema9 = ctx.ema(closes, self.EMA_SLOW)
        rsi14 = ctx.rsi(closes, self.RSI_PERIOD)
        adx = ctx.talib.ADX(bars, timeperiod=14)
'''
    specs = talib_indicators.parse_indicator_specs(src, ema_fast=5, ema_slow=9)
    names = {(s["fn"], s["params"].get("timeperiod")) for s in specs}
    assert ("EMA", 5) in names
    assert ("EMA", 9) in names
    assert ("RSI", 14) in names
    assert ("ADX", 14) in names
    rsi = next(s for s in specs if s["fn"] == "RSI")
    assert rsi["pane"] == "osc"
    ema = next(s for s in specs if s["fn"] == "EMA")
    assert ema["pane"] == "price"


def test_parse_script_meta_includes_overlays():
    meta = python_runner.parse_script_meta(python_runner.DEFAULT_TEMPLATE)
    assert meta["ema_fast"] == 5
    assert meta["ema_slow"] == 9
    fns = [s["fn"] for s in meta["overlays"]]
    assert fns.count("EMA") >= 2


def test_vwap_resets_each_session():
    bars = []
    # Two IST days, unix times around 09:15 IST
    day1 = 1757214000  # placeholder; function only needs date change
    for i in range(3):
        bars.append({
            "open_ts": day1 + i * 300,
            "high": 100 + i,
            "low": 99 + i,
            "close": 99.5 + i,
            "volume": 10,
        })
    later = day1 + 24 * 3600
    for i in range(3):
        bars.append({
            "open_ts": later + i * 300,
            "high": 200 + i,
            "low": 199 + i,
            "close": 199.5 + i,
            "volume": 10,
        })
    out = talib_indicators.vwap(bars)
    assert out[2] is not None
    assert out[3] is not None
    first_session_last = out[2]
    second_session_first = out[3]
    assert second_session_first != first_session_last


def test_sandbox_still_rejects_talib_import():
    src = '''
import talib
class Strategy:
    def on_start(self, ctx):
        pass
'''
    try:
        python_runner.validate_source(src)
        assert False, "expected StrategyCodeError"
    except python_runner.StrategyCodeError as exc:
        assert "talib" in str(exc).lower()
