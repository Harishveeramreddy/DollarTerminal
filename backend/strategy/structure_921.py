"""9-21 EMA pullback structure detection (pure code, no AI, no I/O).

This module is the deterministic replacement for the *visualised* swing /
pullback judgement in the Trade Hunter 9-21 EMA playlist:

* Swing high/low  = 2-bar fractal, confirmed only after 2 right candles
  (no repainting), with an ATR-scaled prominence filter.
* Reference swing = nearest confirmed, still-unbroken swing in the trade
  direction within a lookback window; a nearer rejection replaces it.
* Pullback        = measurable state: EMA 9/21 wick touch, depth
  15-65% of the impulse leg and >= 0.30 ATR, <= 6 candles, no 5m close
  beyond EMA 21 against the trend.
* Entry trigger   = completed 5m candle closes beyond the pullback
  extreme, beyond EMA 9, and beyond the reference swing.

The same engine drives paper (sandbox), backtest and live: the strategy
script feeds it closed spot candles and executes its events through
``ctx``; only the execution venue behind ``ctx`` changes with mode.

No daily loss limit is implemented here (removed at Harish's request
2026-12-21). Per-trade stop-loss and max-trades-per-day are the only
loss controls.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Optional

# Strategy states
IDLE = "IDLE"
ARMED = "ARMED"            # crossover seen, impulse leg forming
PULLBACK = "PULLBACK"
TRIGGERED = "TRIGGERED"    # awaiting strategy confirm/reject (same candle)
IN_TRADE = "IN_TRADE"
COOLDOWN = "COOLDOWN"
DONE_FOR_DAY = "DONE_FOR_DAY"

LONG = "LONG"
SHORT = "SHORT"


@dataclass
class Swing:
    index: int          # bar index of the swing candle
    ts: float           # open_ts of the swing candle
    price: float
    kind: str           # "high" | "low"
    prominence: float
    confirmed_index: int  # first bar index at which it is known (index + n)


@dataclass
class Params:
    swing_n: int = 2
    min_swing_pts: float = 10.0
    min_swing_atr_mult: float = 0.35
    swing_lookback: int = 30
    pullback_min_depth_ratio: float = 0.15
    pullback_max_depth_ratio: float = 0.65
    pullback_min_depth_atr_mult: float = 0.30
    pullback_max_candles: int = 6
    pullback_ema21_tolerance_atr: float = 0.25
    armed_max_candles: int = 12
    sl_buffer_pts: float = 5.0
    min_risk_pts: float = 15.0
    max_risk_pts: float = 40.0
    target_r_mult: float = 2.0
    breakeven_r_mult: float = 1.0
    premium_stop_r_mult: float = 0.75
    time_stop_seconds: int = 3600
    max_trades_per_day: int = 2
    entry_start_hhmm: int = 930
    entry_cutoff_hhmm: int = 1430
    square_off_hhmm: int = 1515
    warmup_bars: int = 60
    ema_min_separation_pts: float = 0.1
    cooldown_candles: int = 1
    stale_gap_seconds: int = 900


def _f(bar: dict[str, Any], key: str) -> float:
    try:
        return float(bar.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def bar_ts(bar: dict[str, Any]) -> float:
    for key in ("open_ts", "timestamp", "ts"):
        try:
            value = float(bar.get(key) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value / 1000.0 if value > 1e12 else value
    return 0.0


def detect_swings(
    bars: list[dict[str, Any]],
    atr: Optional[float],
    n: int = 2,
    min_pts: float = 10.0,
    min_atr_mult: float = 0.35,
) -> list[Swing]:
    """Confirmed fractal swings only — a swing at bar i is returned only
    when bars i+1..i+n exist, so using it never repaints / looks ahead."""
    threshold = max(float(min_pts), float(min_atr_mult) * float(atr or 0.0))
    swings: list[Swing] = []
    for i in range(n, len(bars) - n):
        high, low = _f(bars[i], "high"), _f(bars[i], "low")
        left_highs = [_f(bars[i - k], "high") for k in range(1, n + 1)]
        right_highs = [_f(bars[i + k], "high") for k in range(1, n + 1)]
        left_lows = [_f(bars[i - k], "low") for k in range(1, n + 1)]
        right_lows = [_f(bars[i + k], "low") for k in range(1, n + 1)]
        if high > max(left_highs) and high >= max(right_highs):
            prominence = min(
                high - min(_f(bars[j], "low") for j in range(i - n, i + 1)),
                high - min(_f(bars[j], "low") for j in range(i, i + n + 1)),
            )
            if prominence >= threshold:
                swings.append(Swing(i, bar_ts(bars[i]), high, "high",
                                    round(prominence, 2), i + n))
        if low < min(left_lows) and low <= min(right_lows):
            prominence = min(
                max(_f(bars[j], "high") for j in range(i - n, i + 1)) - low,
                max(_f(bars[j], "high") for j in range(i, i + n + 1)) - low,
            )
            if prominence >= threshold:
                swings.append(Swing(i, bar_ts(bars[i]), low, "low",
                                    round(prominence, 2), i + n))
    return swings


def reference_swing(
    bars: list[dict[str, Any]],
    swings: list[Swing],
    direction: str,
    close: float,
    lookback: int = 30,
) -> Optional[Swing]:
    """Nearest confirmed unbroken swing in the trade direction.

    Long: nearest swing high above ``close`` within ``lookback`` bars of
    the latest bar. Short: nearest swing low below ``close``. ``None``
    means price is already beyond every recent swing (confirmation
    already satisfied — no chasing a level that does not exist).
    """
    latest = len(bars) - 1
    candidates = []
    for swing in swings:
        if latest - swing.index > lookback:
            continue
        if direction == LONG and swing.kind == "high" and swing.price > close:
            candidates.append(swing)
        if direction == SHORT and swing.kind == "low" and swing.price < close:
            candidates.append(swing)
    if not candidates:
        return None
    return min(candidates, key=lambda s: abs(s.price - close))


def ema_series(values: list[float], period: int) -> list[Optional[float]]:
    """Plain EMA (SMA-seeded) for chart/tests; live strategy uses ctx.ema."""
    out: list[Optional[float]] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    k = 2.0 / (period + 1.0)
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    prev = seed
    for i in range(period, len(values)):
        prev = values[i] * k + prev * (1.0 - k)
        out[i] = prev
    return out


@dataclass
class Ema921Engine:
    """State machine fed one completed candle at a time.

    ``on_candle`` returns event dicts ``{kind, message, payload}``.
    A ``ema921_trigger`` event carries the full trade plan; the caller
    must answer with ``confirm_entry(...)`` or ``reject_trigger(reason)``
    before the next candle. Exit events transition to COOLDOWN
    immediately (caller flattens; live pending-exit handling is the
    strategy script's job, mirroring the flagship strategy).
    """

    params: Params = field(default_factory=Params)
    state: str = IDLE
    direction: Optional[str] = None
    day: Optional[str] = None
    trades_today: int = 0
    setup_id: Optional[str] = None
    used_setups: set = field(default_factory=set)
    arm_index: int = -1
    impulse_origin: float = 0.0
    impulse_extreme: float = 0.0
    ref_swing_price: Optional[float] = None
    direct_breakout_logged: bool = False
    pullback: dict[str, Any] = field(default_factory=dict)
    trade: dict[str, Any] = field(default_factory=dict)
    cooldown_until_index: int = -1
    last_bar_ts: float = 0.0
    last_index: int = -1
    _reentry_candidate: dict[str, Any] = field(default_factory=dict)

    # -- helpers ---------------------------------------------------------
    def _event(self, kind: str, message: str, **payload: Any) -> dict[str, Any]:
        payload.setdefault("state", self.state)
        payload.setdefault("direction", self.direction)
        payload.setdefault("setup_id", self.setup_id)
        payload.setdefault("trades_today", self.trades_today)
        return {"kind": kind, "message": message, "payload": payload}

    def _reset_setup(self) -> None:
        self.direction = None
        self.setup_id = None
        self.arm_index = -1
        self.ref_swing_price = None
        self.direct_breakout_logged = False
        self.pullback = {}

    def _to_idle_or_done(self) -> None:
        self._reset_setup()
        self.state = (
            DONE_FOR_DAY
            if self.trades_today >= self.params.max_trades_per_day
            else IDLE
        )

    def _start_cooldown(self, index: int) -> None:
        self._reset_setup()
        self.trade = {}
        self.cooldown_until_index = max(index, self.last_index) + self.params.cooldown_candles
        self.state = COOLDOWN

    # -- main candle entry point ----------------------------------------
    def on_candle(
        self,
        bars: list[dict[str, Any]],
        ema_fast: list[Optional[float]],
        ema_slow: list[Optional[float]],
        atr: Optional[float],
        hhmm: int,
        day: str,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        if not bars:
            return events
        bar = bars[-1]
        index = len(bars) - 1
        self.last_index = index
        ts = bar_ts(bar)
        close, high, low, open_ = (_f(bar, "close"), _f(bar, "high"),
                                   _f(bar, "low"), _f(bar, "open"))
        p = self.params

        if self.day is not None and day != self.day:
            if self.state == IN_TRADE:
                events.append(self._exit_event("day_rollover", close, ts))
            self.trades_today = 0
            self._reset_setup()
            self.trade = {}
            self.state = IDLE
            self._reentry_candidate = {}
        self.day = day

        stale = (
            self.last_bar_ts > 0
            and ts - self.last_bar_ts > p.stale_gap_seconds
            and self.state in (ARMED, PULLBACK)
        )
        self.last_bar_ts = ts
        if stale:
            events.append(self._event(
                "ema921_skip", "setup invalidated: stale candle gap",
                reason="stale_data", bar_index=index, ts=ts))
            self._to_idle_or_done()
            return events

        if len(bars) < p.warmup_bars or len(ema_fast) < 2 or len(ema_slow) < 2:
            return events
        e9, e9_prev = ema_fast[-1], ema_fast[-2]
        e21, e21_prev = ema_slow[-1], ema_slow[-2]
        if None in (e9, e9_prev, e21, e21_prev):
            return events
        atr_v = float(atr or 0.0)

        if self.state == COOLDOWN:
            if index > self.cooldown_until_index:
                self._to_idle_or_done()
            else:
                return events
        if self.state == DONE_FOR_DAY:
            return events
        if self.state == IN_TRADE:
            events.extend(self._manage_trade_candle(
                bar, index, ts, hhmm, e9, e21))
            return events
        if self.state == TRIGGERED:
            # Caller failed to confirm/reject; consume the setup safely.
            events.append(self._event(
                "ema921_skip", "trigger not confirmed by caller; consumed",
                reason="unconfirmed_trigger", bar_index=index, ts=ts))
            self._start_cooldown(index)
            return events

        cross_up = e9_prev <= e21_prev and e9 > e21
        cross_down = e9_prev >= e21_prev and e9 < e21
        separated = abs(e9 - e21) >= p.ema_min_separation_pts

        if self.state == IDLE:
            if hhmm > p.entry_cutoff_hhmm:
                return events
            if self.trades_today >= p.max_trades_per_day:
                self.state = DONE_FOR_DAY
                return events
            if separated and (cross_up or cross_down):
                self.direction = LONG if cross_up else SHORT
                self.state = ARMED
                self.arm_index = index
                self.setup_id = "%s-%d-%s" % (day, int(ts), self.direction)
                self.impulse_origin = low if cross_up else high
                self.impulse_extreme = high if cross_up else low
                self.direct_breakout_logged = False
                self._reentry_candidate = {}
                ref = reference_swing(bars, detect_swings(
                    bars, atr_v, p.swing_n, p.min_swing_pts,
                    p.min_swing_atr_mult), self.direction, close,
                    p.swing_lookback)
                self.ref_swing_price = ref.price if ref else None
                events.append(self._event(
                    "ema921_armed",
                    "EMA9/21 crossover %s armed (direction only, no entry)"
                    % self.direction,
                    bar_index=index, ts=ts, close=close, ema9=e9, ema21=e21,
                    reference_swing=self.ref_swing_price))
            else:
                events.extend(self._shadow_reentry(
                    bar, index, ts, e9, e21))
            return events

        # ARMED or PULLBACK
        direction = self.direction or LONG
        long_side = direction == LONG
        opposite_cross = cross_down if long_side else cross_up
        close_beyond_ema21 = close < e21 if long_side else close > e21
        if opposite_cross or close_beyond_ema21:
            events.append(self._event(
                "ema921_skip", "setup invalidated: %s" % (
                    "opposite crossover" if opposite_cross
                    else "close beyond EMA21 against trend"),
                reason="opposite_crossover" if opposite_cross
                else "close_beyond_ema21",
                bar_index=index, ts=ts, close=close, ema9=e9, ema21=e21))
            self._to_idle_or_done()
            return events
        if index - self.arm_index > p.armed_max_candles and self.state == ARMED:
            events.append(self._event(
                "ema921_skip", "setup stale: no pullback within %d candles"
                % p.armed_max_candles,
                reason="armed_stale", bar_index=index, ts=ts))
            self._to_idle_or_done()
            return events

        # Refresh reference swing (nearer rejection replaces older).
        ref = reference_swing(bars, detect_swings(
            bars, atr_v, p.swing_n, p.min_swing_pts, p.min_swing_atr_mult),
            direction, close, p.swing_lookback)
        if ref is not None:
            self.ref_swing_price = ref.price

        if self.state == ARMED:
            new_extreme = (
                high > self.impulse_extreme if long_side
                else low < self.impulse_extreme)
            if new_extreme:
                self.impulse_extreme = high if long_side else low
            # Direct breakout without pullback: shadow only in v1.
            if (self.ref_swing_price is not None
                    and not self.direct_breakout_logged
                    and ((long_side and close > self.ref_swing_price)
                         or (not long_side and close < self.ref_swing_price))):
                self.direct_breakout_logged = True
                events.append(self._event(
                    "ema921_shadow",
                    "direct swing breakout without pullback (shadow only)",
                    reason="direct_breakout", bar_index=index, ts=ts,
                    close=close, reference_swing=self.ref_swing_price))
            prev = bars[-2]
            pullback_start = (not new_extreme) and (
                (close < open_ or close < _f(prev, "low")) if long_side
                else (close > open_ or close > _f(prev, "high")))
            if pullback_start:
                self.state = PULLBACK
                self.pullback = {
                    "start_index": index,
                    "extreme": low if long_side else high,
                    "max_high": high,
                    "min_low": low,
                    "ema_touch": self._ema_touch(bar, e9, e21),
                    "closed_beyond_ema21": False,
                }
                events.append(self._event(
                    "ema921_pullback", "pullback started",
                    bar_index=index, ts=ts, close=close,
                    impulse_extreme=self.impulse_extreme,
                    pullback_extreme=self.pullback["extreme"],
                    ema_touch=self.pullback["ema_touch"]))
            return events

        # PULLBACK. Trigger level/extreme are from pullback candles
        # BEFORE the current candle: close can never exceed a max-high
        # that already includes the current candle's own high.
        pb = self.pullback
        trigger_level = pb["max_high"] if long_side else pb["min_low"]
        pb["ema_touch"] = pb["ema_touch"] or self._ema_touch(bar, e9, e21)
        duration = index - int(pb["start_index"]) + 1
        impulse_len = abs(self.impulse_extreme - self.impulse_origin)
        depth = abs(self.impulse_extreme - pb["extreme"])
        depth_ratio = depth / impulse_len if impulse_len > 0 else 0.0

        resumed = (close > self.impulse_extreme if long_side
                   else close < self.impulse_extreme)
        trigger_close = close > trigger_level if long_side else close < trigger_level
        if not trigger_close:
            pb["extreme"] = (min(pb["extreme"], low) if long_side
                             else max(pb["extreme"], high))
            pb["max_high"] = max(pb["max_high"], high)
            pb["min_low"] = min(pb["min_low"], low)
        # A trigger close beyond the pullback extreme is the entry, even
        # if it also exceeds the impulse extreme; only a non-trigger
        # resumption (e.g. gap through without pullback-break structure)
        # is treated as pullback-failed below via duration/depth checks.
        if duration > p.pullback_max_candles:
            events.append(self._event(
                "ema921_skip", "pullback stale: %d candles" % duration,
                reason="pullback_stale", bar_index=index, ts=ts,
                duration=duration))
            self._to_idle_or_done()
            return events
        if depth_ratio > p.pullback_max_depth_ratio:
            events.append(self._event(
                "ema921_skip", "pullback too deep: %.0f%% of impulse"
                % (depth_ratio * 100),
                reason="pullback_too_deep", bar_index=index, ts=ts,
                depth_ratio=round(depth_ratio, 3)))
            self._to_idle_or_done()
            return events
        if not trigger_close:
            if resumed:
                events.append(self._event(
                    "ema921_shadow",
                    "trend resumed without pullback-break trigger (shadow)",
                    reason="resumed_without_trigger",
                    bar_index=index, ts=ts, close=close))
                self._to_idle_or_done()
            return events

        # Trigger candle: validate the full pullback definition.
        reasons = []
        if not pb["ema_touch"]:
            reasons.append("no_ema_touch")
        if depth_ratio < p.pullback_min_depth_ratio:
            reasons.append("pullback_too_shallow")
        if atr_v > 0 and depth < p.pullback_min_depth_atr_mult * atr_v:
            reasons.append("pullback_depth_below_atr")
        if long_side and pb["extreme"] < e21 - p.pullback_ema21_tolerance_atr * atr_v:
            reasons.append("pullback_sliced_ema21")
        if not long_side and pb["extreme"] > e21 + p.pullback_ema21_tolerance_atr * atr_v:
            reasons.append("pullback_sliced_ema21")
        if long_side and close <= e9:
            reasons.append("close_not_beyond_ema9")
        if not long_side and close >= e9:
            reasons.append("close_not_beyond_ema9")
        ref_broken = (
            self.ref_swing_price is None
            or (close > self.ref_swing_price if long_side
                else close < self.ref_swing_price))
        if not ref_broken:
            reasons.append("reference_swing_unbroken")
        if hhmm < p.entry_start_hhmm or hhmm > p.entry_cutoff_hhmm:
            reasons.append("outside_entry_window")
        if self.setup_id in self.used_setups:
            reasons.append("duplicate_setup")

        sl_spot = (pb["extreme"] - p.sl_buffer_pts if long_side
                   else pb["extreme"] + p.sl_buffer_pts)
        risk_pts = abs(close - sl_spot)
        if risk_pts < p.min_risk_pts or risk_pts > p.max_risk_pts:
            reasons.append("risk_out_of_range")

        payload = {
            "bar_index": index, "ts": ts, "close": close,
            "entry_spot": close, "sl_spot": round(sl_spot, 2),
            "risk_pts": round(risk_pts, 2),
            "target_spot": round(
                close + p.target_r_mult * risk_pts if long_side
                else close - p.target_r_mult * risk_pts, 2),
            "breakeven_spot": round(
                close + p.breakeven_r_mult * risk_pts if long_side
                else close - p.breakeven_r_mult * risk_pts, 2),
            "pullback_extreme": pb["extreme"],
            "pullback_start_index": int(pb["start_index"]),
            "impulse_extreme": self.impulse_extreme,
            "depth_ratio": round(depth_ratio, 3),
            "duration_candles": duration,
            "ema_touch": bool(pb["ema_touch"]),
            "reference_swing": self.ref_swing_price,
            "ema9": e9, "ema21": e21, "atr": atr_v,
        }
        if reasons:
            events.append(self._event(
                "ema921_shadow",
                "pullback trigger rejected: %s (shadow only)"
                % ",".join(reasons),
                reason=",".join(reasons), **payload))
            self.used_setups.add(self.setup_id)
            self._start_cooldown(index)
            return events

        self.state = TRIGGERED
        self.trade = dict(payload)
        self.trade["direction"] = direction
        events.append(self._event(
            "ema921_trigger",
            "pullback-break trigger %s entry %.2f SL %.2f target %.2f R %.1f"
            % (direction, close, sl_spot, payload["target_spot"], risk_pts),
            **payload))
        return events

    @staticmethod
    def _ema_touch(bar: dict[str, Any], e9: float, e21: float) -> bool:
        low, high = _f(bar, "low"), _f(bar, "high")
        return (low <= e9 <= high) or (low <= e21 <= high)

    def _shadow_reentry(self, bar, index, ts, e9, e21):
        """Opposite-candle EMA-touch re-entry: shadow-logged only in v1."""
        close, open_ = _f(bar, "close"), _f(bar, "open")
        high, low = _f(bar, "high"), _f(bar, "low")
        cand = self._reentry_candidate
        events = []
        if cand:
            age = index - int(cand["index"])
            long_side = cand["direction"] == LONG
            confirmed = (
                close > cand["high"] and close > e9 if long_side
                else close < cand["low"] and close < e9)
            if confirmed and age <= 3:
                events.append(self._event(
                    "ema921_shadow",
                    "re-entry setup %s (shadow only in v1)" % cand["direction"],
                    reason="reentry", bar_index=index, ts=ts, close=close,
                    direction=cand["direction"]))
                self._reentry_candidate = {}
                return events
            if age > 3:
                self._reentry_candidate = {}
                cand = {}
        if e9 > e21 and close < open_ and self._ema_touch(bar, e9, e21):
            self._reentry_candidate = {
                "direction": LONG, "index": index, "high": high, "low": low}
        elif e9 < e21 and close > open_ and self._ema_touch(bar, e9, e21):
            self._reentry_candidate = {
                "direction": SHORT, "index": index, "high": high, "low": low}
        return events

    # -- trade lifecycle --------------------------------------------------
    def confirm_entry(
        self, *, entry_premium: float, qty: int, lots: int, ts: float,
        symbol: str = "", strike: Any = None, expiry: Any = None,
    ) -> dict[str, Any]:
        if self.state != TRIGGERED:
            raise RuntimeError("confirm_entry without trigger (state=%s)"
                               % self.state)
        self.trade.update({
            "entry_premium": float(entry_premium), "qty": int(qty),
            "lots": int(lots), "entry_ts": float(ts), "symbol": symbol,
            "strike": strike, "expiry": expiry,
            "sl_spot_current": self.trade["sl_spot"],
            "breakeven_armed": False,
            "premium_stop_pts": round(
                self.params.premium_stop_r_mult * self.trade["risk_pts"], 2),
            "mfe_spot_pts": 0.0, "mae_spot_pts": 0.0,
        })
        self.used_setups.add(self.setup_id)
        self.trades_today += 1
        self.state = IN_TRADE
        return self._event(
            "ema921_entry",
            "entry confirmed %s %s lots=%d premium=%.2f"
            % (self.direction, symbol, lots, entry_premium),
            **{k: v for k, v in self.trade.items()})

    def update_entry_fill(self, premium: float, qty: int) -> None:
        """Align premium-stop reference with the actual fill (live/paper)."""
        if self.state == IN_TRADE and premium and float(premium) > 0:
            self.trade["entry_premium"] = float(premium)
            if qty:
                self.trade["qty"] = int(qty)

    def reject_trigger(self, reason: str, index: int) -> dict[str, Any]:
        event = self._event(
            "ema921_skip", "trigger skipped: %s" % reason,
            reason=reason, bar_index=index,
            **{k: self.trade.get(k) for k in
               ("entry_spot", "sl_spot", "target_spot", "risk_pts")})
        self.used_setups.add(self.setup_id)
        self._start_cooldown(index)
        return event

    def _exit_event(self, reason: str, spot: float, ts: float,
                    premium: Optional[float] = None) -> dict[str, Any]:
        trade = dict(self.trade)
        event = self._event(
            "ema921_exit", "exit %s spot=%.2f" % (reason, spot),
            reason=reason, exit_spot=spot, exit_ts=ts,
            exit_premium=premium, **trade)
        index = int(trade.get("bar_index") or 0)
        self._start_cooldown(max(index, self.cooldown_until_index))
        return event

    def _manage_trade_candle(self, bar, index, ts, hhmm, e9, e21):
        close = _f(bar, "close")
        return self._manage_trade(close, None, ts, hhmm, index)

    def on_tick(self, spot: float, premium: Optional[float], ts: float,
                hhmm: int) -> list[dict[str, Any]]:
        """Intrabar protective checks (SL/target/premium stop/square-off).

        Pessimistic ordering: stop-loss is evaluated before target, so a
        candle/tick that touches both exits at the stop.
        """
        if self.state != IN_TRADE or not spot:
            return []
        return self._manage_trade(float(spot), premium, ts, hhmm, None)

    def _manage_trade(self, spot, premium, ts, hhmm, index):
        trade = self.trade
        long_side = trade.get("direction") == LONG
        entry = float(trade["entry_spot"])
        move = spot - entry if long_side else entry - spot
        trade["mfe_spot_pts"] = max(float(trade.get("mfe_spot_pts") or 0.0), move)
        trade["mae_spot_pts"] = min(float(trade.get("mae_spot_pts") or 0.0), move)
        sl = float(trade.get("sl_spot_current") or trade["sl_spot"])
        target = float(trade["target_spot"])
        p = self.params

        # 1) Stop-loss first (pessimistic intrabar ordering).
        if (long_side and spot <= sl) or (not long_side and spot >= sl):
            reason = "breakeven" if trade.get("breakeven_armed") else "stop_loss"
            return [self._exit_event(reason, spot, ts, premium)]
        # 2) Premium hard stop (theta / IV crush protection).
        entry_premium = float(trade.get("entry_premium") or 0.0)
        if premium is not None and entry_premium > 0:
            if entry_premium - float(premium) >= float(
                    trade.get("premium_stop_pts") or math.inf):
                return [self._exit_event("premium_stop", spot, ts, premium)]
        # 3) Target.
        if (long_side and spot >= target) or (not long_side and spot <= target):
            return [self._exit_event("target", spot, ts, premium)]
        # 4) Breakeven arm at +1R.
        events = []
        if not trade.get("breakeven_armed") and move >= float(
                trade["risk_pts"]) * p.breakeven_r_mult:
            trade["breakeven_armed"] = True
            trade["sl_spot_current"] = entry
            events.append(self._event(
                "ema921_breakeven", "SL moved to entry at +1R spot=%.2f" % spot,
                bar_index=index, ts=ts, spot=spot))
        # 5) Time stop / square-off.
        if ts - float(trade.get("entry_ts") or ts) >= p.time_stop_seconds:
            events.append(self._exit_event("time_stop", spot, ts, premium))
        elif hhmm >= p.square_off_hhmm:
            events.append(self._exit_event("square_off", spot, ts, premium))
        return events

    def force_exit(self, reason: str, spot: float, ts: float,
                   premium: Optional[float] = None) -> Optional[dict[str, Any]]:
        if self.state != IN_TRADE:
            return None
        return self._exit_event(reason, spot, ts, premium)
