from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def parse_hhmm(value):
    """``09:30``, ``930``, or ``9:30`` -> integer HHMM."""
    if isinstance(value, int):
        return int(value)
    text = str(value).strip()
    if ":" in text:
        hour, minute = text.split(":", 1)
        return int(hour) * 100 + int(minute[:2])
    return int(text)


def clock_from_ts(ts):
    try:
        moment = datetime.fromtimestamp(float(ts), IST)
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    return {
        "hour": moment.hour,
        "minute": moment.minute,
        "second": moment.second,
        "hhmm": moment.hour * 100 + moment.minute,
        "time": moment.strftime("%H:%M:%S"),
        "date": moment.date(),
    }


def minutes_of(now):
    return int(now["hour"]) * 60 + int(now["minute"])


def bar_open_ts(bar):
    return bar.get("open_ts") or bar.get("timestamp") or bar.get("time")


def opening_range_levels(bars, start_hhmm, end_hhmm, session_date):
    """High/low of completed candles whose open is inside [start, end)."""
    highs = []
    lows = []
    for bar in bars:
        clock = clock_from_ts(bar_open_ts(bar))
        if clock is None or clock["date"] != session_date:
            continue
        if clock["hhmm"] < start_hhmm or clock["hhmm"] >= end_hhmm:
            continue
        try:
            highs.append(float(bar["high"]))
            lows.append(float(bar["low"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not highs:
        return None
    return max(highs), min(lows)


def candle_body_ratio(bar):
    try:
        high = float(bar["high"])
        low = float(bar["low"])
        close = float(bar["close"])
        open_ = float(bar["open"])
    except (KeyError, TypeError, ValueError):
        return None
    span = high - low
    if span <= 0:
        return None
    return abs(close - open_) / span


def _yn(flag):
    return "true" if flag else "false"


def recent_ema_cross(fast, mid, max_age):
    """Most recent EMA5/EMA8 cross inside ``max_age`` completed bars.

    Returns ``("CE"|"PE", age)`` or ``(None, None)``. Age 0 is the latest bar.
    An opposite cross closer than an older cross wins, so one setup cannot
    be reused after it has flipped.
    """
    count = min(len(fast), len(mid))
    for age in range(int(max_age) + 1):
        current = count - 1 - age
        previous = current - 1
        if previous < 0:
            break
        left_fast, left_mid = fast[previous], mid[previous]
        right_fast, right_mid = fast[current], mid[current]
        if None in (left_fast, left_mid, right_fast, right_mid):
            continue
        if left_fast <= left_mid and right_fast > right_mid:
            return "CE", age
        if left_fast >= left_mid and right_fast < right_mid:
            return "PE", age
    return None, None


# Ten-point trend score. A setup is eligible at MIN_TREND_SCORE.
# Summaries such as ema_alignment are logged, but they are not extra points.
SCORE_COMPONENTS = (
    ("ema5_vs_ema8", "EMA5/EMA8 alignment"),
    ("ema_separation", "EMA separation"),
    ("ema5_slope", "EMA5 slope"),
    ("ema8_slope", "EMA8 slope"),
    ("vwap", "VWAP"),
    ("adx", "ADX"),
    ("candle_strength", "candle strength"),
    ("continuation_trigger", "continuation trigger"),
    ("opening_range_break", "opening range break"),
    ("extension_ok", "extension"),
)


class Strategy:
    """
    Selective NIFTY 5-minute EMA trend strategy.

    Futures (current month, 5-minute closes) generate the signal.
    Execution buys the nearest ITM weekly option.

    Two entry modes share one trend score:

      * fresh EMA5/EMA8 crossover, valid for CROSSOVER_VALID_BARS
        (the crossover bar plus that many later bars)
      * trend continuation, with no new crossover required, when price
        breaks the previous candle or rejects a pullback to EMA8

    VWAP, ADX, candle strength, and the opening range add score points.
    They are not an all-or-nothing gate. Continuation entries also need
    a trending ADX, room before the extension limit, and a free slot in
    the current trend leg.

    The option is managed from the actual average fill:
      * stop at OPTION_STOP_LOSS_PERCENT below the fill
      * at TARGET_POINTS, sell PARTIAL_EXIT_PERCENT and trail the rest
      * the runner exits at breakeven or on a confirmed EMA8 / prior-candle trail

    Parameters are the class attributes below. A run can override them
    with ``ctx.config["strategy"]`` (or ``strategy_params``) using the
    same names.
    """

    INTERVAL = "5m"

    EMA_FAST = 5
    EMA_MID = 8
    EMA_SLOW = 21
    EMA_ENTRY = 8
    EMA_TREND = 21

    ATR_PERIOD = 14
    EMA_SLOPE_LOOKBACK = 1
    # Legacy config key. EMA21 slope is no longer an entry gate.
    EMA21_SLOPE_STRICT = True

    CAPITAL_FRACTION = 0.80
    FUT_EXPIRY = "current_month"
    EXPIRY = "current_week"
    LOT_SIZE = 65
    OPTION_STRIKE_COUNT = 15
    MAX_LOTS_PER_ORDER = 20

    ENTRY_START_TIME = "09:30"
    ENTRY_END_TIME = "14:30"
    ENTRY_START_HHMM = 930
    ENTRY_CUTOFF_HHMM = 1430

    OPENING_RANGE_START = "09:15"
    OPENING_RANGE_END = "09:30"

    MIN_EMA_SEPARATION_ATR = 0.05
    FALLBACK_SEPARATION_PCT = 0.02
    MIN_BODY_RATIO = 0.40
    # Distance from EMA8, measured in ATR. Above this, wait for a pullback.
    MAX_EXTENSION_ATR = 1.00
    # Crossover bar plus this many later 5-minute bars (age 0..4 at the default).
    CROSSOVER_VALID_BARS = 4
    # Legacy name. Used only when config overrides it and not CROSSOVER_VALID_BARS.
    MAX_CROSSOVER_AGE_BARS = 4
    CROSSOVER_LOOKBACK_BARS = 48

    ADX_PERIOD = 14
    ADX_MIN = 18
    ADX_WEAK = 16
    MIN_TREND_SCORE = 6
    TREND_SCORE_MAX = 10

    CONTINUATION_COOLDOWN_BARS = 1
    MAX_CONTINUATION_ENTRIES_PER_TREND = 2
    PULLBACK_EMA = 8
    # A wick this many ATRs beyond the pullback EMA still counts as an approach.
    PULLBACK_APPROACH_ATR = 0.15
    ALLOW_OR_BREAKOUT_BONUS = True
    ONE_POSITION_AT_A_TIME = True

    OPTION_STOP_LOSS_PERCENT = 10.0
    STOP_LOSS_PCT = -10.0
    TARGET_POINTS = 15.0
    POINTS_TARGET = 15.0
    PARTIAL_EXIT_PERCENT = 50
    PARTIAL_EXIT_PCT = 50

    BREAKEVEN_AFTER_TARGET = True
    BREAKEVEN_BUFFER_POINTS = 2.0
    RUNNER_TRAILING_MODE = "EMA8"

    STOP_LOSS_COOLDOWN_MINUTES = 20
    MAX_CONSECUTIVE_LOSSES = 2
    LOSS_STREAK_COOLDOWN_MINUTES = 30
    MAX_TRADES_PER_DAY = 3
    MAX_DAILY_LOSS_PERCENT = 2.0
    ONE_ENTRY_PER_SIGNAL = True

    ENABLE_VWAP_FILTER = True
    ENABLE_OPENING_RANGE_FILTER = True
    ENABLE_EMA_SLOPE_FILTER = True
    ENABLE_EMA_SEPARATION_FILTER = True
    ENABLE_CANDLE_FILTER = True
    ENABLE_EXTENSION_FILTER = True
    VWAP_FILTER_ENABLED = True
    OPENING_RANGE_FILTER_ENABLED = True

    MONITOR_SEC = 10

    def __init__(self):
        self.fut = None
        self.side = None
        self.opt = None
        self.entry_px = None
        self.phase = None
        self.last_check = None
        self.exit_reason = None
        self.qty_at_order = None
        self._config_applied = False
        self._now = None
        self._day = None
        self.day_start_capital = 0.0
        self.day_realized = 0.0
        self.trade_realized = 0.0
        self.trades_today = 0
        self.consecutive_losses = 0
        self.sl_block_day = None
        self.sl_block_until_min = None
        self.streak_block_day = None
        self.streak_block_until_min = None
        self.used_signals = set()
        self.used_setups = set()
        self._seen_fills = set()
        self._defer_resolve = False
        self._clear_trend_memory()

    def _apply_runtime_config(self, ctx):
        if self._config_applied:
            return
        self._config_applied = True
        cfg = getattr(ctx, "config", None) or {}
        params = {}
        if isinstance(cfg, dict):
            for nest in ("strategy", "strategy_params"):
                block = cfg.get(nest)
                if isinstance(block, dict):
                    params.update(block)
        known = {name for name in self.__class__.__dict__ if name.isupper()}
        applied = []
        for key, value in params.items():
            if key in known:
                self.__dict__[key] = value
                applied.append(key)
        if applied:
            ctx.log("config override: " + ", ".join(sorted(applied)))

    def _entry_start_hhmm(self):
        return parse_hhmm(self.ENTRY_START_TIME)

    def _entry_end_hhmm(self):
        return parse_hhmm(self.ENTRY_END_TIME)

    def _or_start_hhmm(self):
        return parse_hhmm(self.OPENING_RANGE_START)

    def _or_end_hhmm(self):
        return parse_hhmm(self.OPENING_RANGE_END)

    def _target_points(self):
        return float(self.TARGET_POINTS)

    def _partial_pct(self):
        return int(self.PARTIAL_EXIT_PERCENT)

    def _stop_loss_pct(self):
        explicit = float(self.OPTION_STOP_LOSS_PERCENT)
        if explicit > 0:
            return -abs(explicit)
        return float(self.STOP_LOSS_PCT)

    def _opening_range_on(self):
        return bool(self.ENABLE_OPENING_RANGE_FILTER and self.OPENING_RANGE_FILTER_ENABLED)

    def _vwap_on(self):
        return bool(self.ENABLE_VWAP_FILTER and self.VWAP_FILTER_ENABLED)

    def _reset_trade_state(self):
        self.side = None
        self.opt = None
        self.entry_px = None
        self.phase = None
        self.last_check = None
        self.exit_reason = None
        self.qty_at_order = None
        self.trade_realized = 0.0

    def _roll_session(self, ctx, day):
        self._day = day
        self.trades_today = 0
        self.day_realized = 0.0
        self.consecutive_losses = 0
        self.sl_block_day = None
        self.sl_block_until_min = None
        self.streak_block_day = None
        self.streak_block_until_min = None
        self.used_signals = set()
        self.used_setups = set()
        self._clear_trend_memory()
        self.day_start_capital = float(ctx.available_cash() or 0.0)
        ctx.log(
            "session %s | day capital Rs %.2f"
            % (day.isoformat(), self.day_start_capital)
        )

    def _sl_blocked(self):
        if self._now is None or self.sl_block_until_min is None:
            return False
        if self.sl_block_day != self._day:
            return False
        return minutes_of(self._now) < self.sl_block_until_min

    def _streak_blocked(self):
        if self._now is None or self.streak_block_until_min is None:
            return False
        if self.streak_block_day != self._day:
            return False
        return minutes_of(self._now) < self.streak_block_until_min

    def _note_stop_loss(self):
        self.consecutive_losses += 1
        if self._now is not None:
            now_min = minutes_of(self._now)
            self.sl_block_day = self._day
            self.sl_block_until_min = now_min + int(self.STOP_LOSS_COOLDOWN_MINUTES)
        if self.consecutive_losses >= int(self.MAX_CONSECUTIVE_LOSSES) and self._now is not None:
            self.streak_block_day = self._day
            self.streak_block_until_min = minutes_of(self._now) + int(self.LOSS_STREAK_COOLDOWN_MINUTES)

    def _note_trade_closed(self, reason):
        if reason == "sl":
            self._note_stop_loss()
            return
        if self.trade_realized > 0:
            self.consecutive_losses = 0

    def _day_loss_hit(self):
        capital = float(self.day_start_capital or 0.0)
        if capital <= 0:
            return False
        limit = capital * float(self.MAX_DAILY_LOSS_PERCENT) / 100.0
        return self.day_realized <= -limit

    def _qty(self, ctx):
        if not self.opt:
            return 0
        return int(ctx.position(self.opt["symbol"], self.opt["exchange"]) or 0)

    def _avg(self, ctx):
        if not self.opt or not hasattr(ctx, "avg_price"):
            return None
        return ctx.avg_price(self.opt["symbol"], self.opt["exchange"])

    def _order_pending(self, ctx):
        if not self.opt or not hasattr(ctx, "pending_orders"):
            return False
        symbol = str(self.opt["symbol"]).upper()
        exchange = str(self.opt["exchange"]).upper()
        for order in ctx.pending_orders() or []:
            if str(order.get("symbol", "")).upper() == symbol and str(order.get("exchange", "")).upper() == exchange:
                return True
        return False

    def _consume_fills(self, ctx):
        if not hasattr(ctx, "fill_events"):
            return
        for event in ctx.fill_events() or []:
            event_id = event.get("id")
            if event_id is not None and event_id in self._seen_fills:
                continue
            if event_id is not None:
                self._seen_fills.add(event_id)
            if not self.opt:
                continue
            if str(event.get("symbol", "")).upper() != str(self.opt["symbol"]).upper():
                continue
            side = str(event.get("side") or event.get("action") or "").upper()
            try:
                price = float(event.get("fill_price") or 0.0)
                qty = int(event.get("quantity") or 0)
            except (TypeError, ValueError):
                continue
            if price <= 0 or qty <= 0:
                continue
            if side == "BUY":
                if self.entry_px is None:
                    self.entry_px = price
                elif self.phase == "PENDING_FILL":
                    self.entry_px = price
                continue
            if self.entry_px is None:
                continue
            delta = (price - float(self.entry_px)) * qty
            self.trade_realized += delta
            self.day_realized += delta

    def _confirm_entry(self, ctx, avg, qty):
        self.entry_px = float(avg)
        self.phase = "FULL"
        self.trades_today += 1
        self.trade_realized = 0.0
        self.last_check = None
        stop = self.entry_px * (1.0 + self._stop_loss_pct() / 100.0)
        ctx.log(
            "ENTRY FILL %s | Symbol=%s | avg=%.2f | qty=%d | stop=%.2f | target=%.2f | trade %d/%d"
            % (
                self.side,
                self.opt["symbol"],
                self.entry_px,
                int(qty),
                stop,
                self.entry_px + self._target_points(),
                self.trades_today,
                int(self.MAX_TRADES_PER_DAY),
            )
        )

    def _finalize_flat(self, ctx, reason):
        ctx.log(
            "trade closed reason=%s trade_pnl=%.2f day_pnl=%.2f consecutive_losses=%d"
            % (reason, self.trade_realized, self.day_realized, self.consecutive_losses)
        )
        self._note_trade_closed(reason)
        if reason == "sl":
            ctx.log(
                "stop-loss cooldown %d min | loss streak %d/%d"
                % (
                    int(self.STOP_LOSS_COOLDOWN_MINUTES),
                    self.consecutive_losses,
                    int(self.MAX_CONSECUTIVE_LOSSES),
                )
            )
        if self._streak_blocked():
            ctx.log(
                "loss-streak cooldown %d min — no new entries"
                % int(self.LOSS_STREAK_COOLDOWN_MINUTES)
            )
        self._reset_trade_state()

    def _resolve_pending(self, ctx):
        # The broker result is visible on the next tick. Do not treat a
        # just-submitted order as rejected before that result arrives.
        defer = self._defer_resolve
        self._defer_resolve = False

        if self.phase == "PENDING_FILL":
            qty = self._qty(ctx)
            avg = self._avg(ctx) or self.entry_px
            if qty > 0 and avg and float(avg) > 0:
                self._confirm_entry(ctx, avg, qty)
            elif defer or self._order_pending(ctx):
                return
            elif not getattr(ctx, "fills_inline", False):
                ctx.log("entry not filled — no position opened, trade not counted")
                self._reset_trade_state()
            return

        if self.phase == "PENDING_PARTIAL":
            qty = self._qty(ctx)
            before = self.qty_at_order if self.qty_at_order is not None else qty
            if qty <= 0:
                self._finalize_flat(ctx, self.exit_reason or "target")
            elif qty < before:
                self.phase = "RUNNER"
                self.qty_at_order = None
                ctx.log("partial fill confirmed — runner active, breakeven stop armed")
            elif defer or self._order_pending(ctx):
                return
            elif not getattr(ctx, "fills_inline", False):
                ctx.log("partial exit not filled — position unchanged")
                self.phase = "FULL"
                self.qty_at_order = None
            return

        if self.phase == "PENDING_EXIT":
            if self._qty(ctx) <= 0:
                self._finalize_flat(ctx, self.exit_reason or "exit")
            elif defer or self._order_pending(ctx):
                return
            elif not getattr(ctx, "fills_inline", False):
                ctx.log("exit not filled — position still open")
                self.phase = "RUNNER" if self.exit_reason in ("breakeven", "runner") else "FULL"
                self.exit_reason = None

    def _monitor_due(self, ctx):
        now = self._now or ctx.now_ist()
        secs = now["hour"] * 3600 + now["minute"] * 60 + now["second"]
        if self.last_check is not None and 0 <= secs - self.last_check < self.MONITOR_SEC:
            return False
        self.last_check = secs
        return True

    def on_start(self, ctx):
        self._apply_runtime_config(ctx)
        self.fut = ctx.futures(self.FUT_EXPIRY)
        if not self.fut:
            ctx.log("No monthly future found")
            return
        ctx.subscribe(self.fut["symbol"], self.fut["exchange"])
        history = ctx.candles(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL,
            days=5,
        )
        ctx.log(
            "Watching %s | pulled %d history bars | entries %s-%s | partial %d%% | SL %.1f%% | target %.1f pts"
            % (
                self.fut["symbol"],
                len(history),
                self.ENTRY_START_TIME,
                self.ENTRY_END_TIME,
                self._partial_pct(),
                abs(self._stop_loss_pct()),
                self._target_points(),
            )
        )
        ctx.log(
            "available cash Rs %.2f (will use %.0f%% per entry)"
            % (ctx.available_cash(), self.CAPITAL_FRACTION * 100)
        )
        ctx.log(
            "entry modes: crossover window %d bars | continuation max %d | "
            "cooldown %d bars | min score %d/%d | ADX>=%.0f | max extension %.2f ATR"
            % (
                self._crossover_window(),
                int(self.MAX_CONTINUATION_ENTRIES_PER_TREND),
                int(self.CONTINUATION_COOLDOWN_BARS),
                int(self.MIN_TREND_SCORE),
                int(self.TREND_SCORE_MAX),
                float(self.ADX_MIN),
                float(self.MAX_EXTENSION_ATR),
            )
        )

    def on_tick(self, ctx, tick):
        self._apply_runtime_config(ctx)
        if not self.fut:
            return

        self._now = ctx.now_ist()
        bar_clock = clock_from_ts(tick.get("timestamp"))
        if bar_clock is not None:
            self._day = self._day or bar_clock["date"]
            if self.day_start_capital <= 0 and bar_clock["date"] == self._day:
                self.day_start_capital = float(ctx.available_cash() or 0.0)
            if self._day != bar_clock["date"]:
                self._roll_session(ctx, bar_clock["date"])
        elif self._day is None:
            self._day = datetime.now(IST).date()
            self.day_start_capital = float(ctx.available_cash() or 0.0)

        if self._now["hhmm"] >= ctx.exit_hhmm:
            if self._qty(ctx) > 0 or (self.phase and self.opt):
                ctx.log("Configured hard exit - closing all positions")
                self._exit_position(ctx, "square_off")
            self._consume_fills(ctx)
            self._resolve_pending(ctx)
            return

        self._consume_fills(ctx)
        self._resolve_pending(ctx)

        if self.phase == "FULL" and self._qty(ctx) > 0:
            if self._monitor_due(ctx):
                if self._exit_stop_loss(ctx):
                    return
                if self._exit_points_target(ctx):
                    return

        if self.phase == "RUNNER" and self._qty(ctx) > 0:
            if self.BREAKEVEN_AFTER_TARGET and self._monitor_due(ctx):
                if self._exit_breakeven(ctx):
                    return

        if tick.get("symbol") != self.fut["symbol"]:
            return

        closed = ctx.on_bar(tick, self.INTERVAL)
        if not closed:
            return

        bars = ctx.closed_bars(self.fut["symbol"], self.fut["exchange"], self.INTERVAL)
        self._log_bar(ctx, closed, bars)

        if len(bars) < self.EMA_SLOW + 5:
            ctx.log(
                "checking data : only %d/%d bars available, waiting for more history"
                % (len(bars), self.EMA_SLOW + 5)
            )
            return

        closes = [b["close"] for b in bars]
        ema5 = ctx.ema(closes, self.EMA_FAST)
        ema8 = ctx.ema(closes, self.EMA_MID)
        ema21 = ctx.ema(closes, self.EMA_SLOW)
        atr_series = ctx.atr(bars, self.ATR_PERIOD)
        vwap_series = ctx.vwap(bars)
        adx_value = self._latest_adx(ctx, bars)

        needed = max(int(self.EMA_SLOPE_LOOKBACK), 1) + 2
        if len(ema5) < needed or ema5[-1] is None or ema8[-1] is None or ema21[-1] is None:
            ctx.log("checking data : EMA values still warming up")
            return

        candle = bars[-1]
        session_day = clock_from_ts(bar_open_ts(candle))
        session_day = session_day["date"] if session_day else self._day
        or_levels = opening_range_levels(
            bars, self._or_start_hhmm(), self._or_end_hhmm(), session_day,
        )
        lookback_bars = max(self._crossover_window(), int(self.CROSSOVER_LOOKBACK_BARS))
        cross_side, cross_age = recent_ema_cross(ema5, ema8, lookback_bars)
        cross_index = None if cross_age is None else len(bars) - 1 - cross_age
        cross_ts = bar_open_ts(bars[cross_index]) if cross_index is not None else None
        cross_clock = clock_from_ts(cross_ts) if cross_ts is not None else None
        signal_ts = bar_open_ts(candle)
        signal_clock = clock_from_ts(signal_ts)

        lookback = int(self.EMA_SLOPE_LOOKBACK)
        snap = {
            "hhmm": self._now["hhmm"],
            "bar_hhmm": signal_clock["hhmm"] if signal_clock else self._now["hhmm"],
            "time": signal_clock["time"] if signal_clock else self._now["time"],
            "bar_index": len(bars) - 1,
            "has_position": self._qty(ctx) > 0 or self.phase in ("FULL", "RUNNER", "PENDING_FILL", "PENDING_PARTIAL", "PENDING_EXIT"),
            "pending_order": self.phase in ("PENDING_FILL", "PENDING_PARTIAL", "PENDING_EXIT") or self._order_pending(ctx),
            "day_loss_hit": self._day_loss_hit(),
            "trades_today": self.trades_today,
            "loss_streak_blocked": self._streak_blocked(),
            "sl_cooldown": self._sl_blocked(),
            "opening_range_ready": or_levels is not None,
            "opening_range_high": or_levels[0] if or_levels else None,
            "opening_range_low": or_levels[1] if or_levels else None,
            "open": float(candle["open"]),
            "high": float(candle["high"]),
            "low": float(candle["low"]),
            "close": float(candle["close"]),
            "ema5": ema5[-1],
            "ema8": ema8[-1],
            "ema21": ema21[-1],
            "pullback_ema": self._pullback_level(ema5[-1], ema8[-1], ema21[-1]),
            "ema5_prev": ema5[-1 - lookback],
            "ema8_prev": ema8[-1 - lookback],
            "ema21_prev": ema21[-1 - lookback],
            "cross_side": cross_side,
            "cross_age": cross_age,
            "cross_index": cross_index,
            "cross_time": cross_clock["time"] if cross_clock else None,
            "atr": atr_series[-1] if atr_series else None,
            "adx": adx_value,
            "vwap": vwap_series[-1] if vwap_series else None,
            "prev_high": float(bars[-2]["high"]) if len(bars) > 1 else None,
            "prev_low": float(bars[-2]["low"]) if len(bars) > 1 else None,
            "signal_key": "%s|%s|%%s" % (self.fut["symbol"], signal_ts),
            "setup_key": None if cross_ts is None else "%s|%s|%%s" % (self.fut["symbol"], cross_ts),
        }

        if self.phase == "RUNNER" and self._qty(ctx) > 0:
            ctx.log(self._format_report(snap, self._position_view(snap)))
            if self.runner_exit_signal(
                self.side,
                snap["close"],
                snap["ema5"],
                snap["ema8"],
                snap["prev_high"],
                snap["prev_low"],
            ):
                ctx.log(
                    "EXIT %s runner : %s trail confirmed on 5m close"
                    % (self.side, self.RUNNER_TRAILING_MODE)
                )
                self._exit_position(ctx, "runner")
            return

        if snap["has_position"] or snap["pending_order"]:
            ctx.log(self._format_report(snap, self._position_view(snap)))
            return

        decision = self.decide(snap)
        ctx.log(self._format_report(snap, decision))
        if not decision["side"]:
            return

        side = decision["side"]
        signal_key = self._keyed(snap.get("signal_key"), side)
        setup_key = self._keyed(snap.get("setup_key"), side)
        if self.ONE_ENTRY_PER_SIGNAL and signal_key and signal_key in self.used_signals:
            ctx.log("no entry : duplicate signal %s" % signal_key)
            return
        # The crossover key blocks a second crossover entry only.
        # A later continuation on the same trend uses its own slot.
        if decision.get("mode") == "crossover" and setup_key and setup_key in self.used_setups:
            ctx.log("no entry : crossover setup already used %s" % setup_key)
            return
        if signal_key:
            self.used_signals.add(signal_key)
        if decision.get("mode") == "crossover" and setup_key:
            self.used_setups.add(setup_key)
        self._enter(ctx, side)

    def decide(self, snap):
        """Return the entry decision for one completed 5-minute bar.

        Fresh crossover is checked first. Continuation is checked only when
        that crossover is missing or does not qualify. Risk limits still
        block both modes.
        """
        analysis = self._analyze(snap)
        blocked = self._risk_block(snap)
        if blocked:
            return self._watch_decision(analysis, blocked)
        return self._pick_entry(snap, analysis)

    def _risk_block(self, snap):
        hhmm = int(snap["hhmm"])
        bar_hhmm = int(snap.get("bar_hhmm") if snap.get("bar_hhmm") is not None else hhmm)
        if hhmm < self._entry_start_hhmm() or bar_hhmm < self._entry_start_hhmm():
            return "session_time"
        if hhmm > self._entry_end_hhmm() or bar_hhmm > self._entry_end_hhmm():
            return "session_time"
        if self.ONE_POSITION_AT_A_TIME and snap.get("has_position"):
            return "position_open"
        if self.ONE_POSITION_AT_A_TIME and snap.get("pending_order"):
            return "pending_order"
        if snap.get("day_loss_hit"):
            return "daily_loss_limit"
        if int(snap.get("trades_today") or 0) >= int(self.MAX_TRADES_PER_DAY):
            return "max_trades"
        if snap.get("loss_streak_blocked"):
            return "loss_streak_cooldown"
        if snap.get("sl_cooldown"):
            return "stop_loss_cooldown"
        return None

    def _latest_adx(self, ctx, bars):
        if not hasattr(ctx, "adx"):
            return None
        try:
            series = ctx.adx(bars, int(self.ADX_PERIOD))
        except Exception as exc:
            ctx.log("ADX unavailable: %s" % exc)
            return None
        if not series:
            return None
        return series[-1]

    def _pullback_level(self, ema5, ema8, ema21):
        period = int(self.PULLBACK_EMA)
        if period == int(self.EMA_FAST):
            return ema5
        if period == int(self.EMA_SLOW):
            return ema21
        return ema8

    def _float_or_none(self, value):
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _num(self, value, digits=2):
        number = self._float_or_none(value)
        if number is None:
            return "na"
        return "%.*f" % (digits, number)

    def _keyed(self, key, side):
        if isinstance(key, str) and "%s" in key:
            try:
                return key % side
            except TypeError:
                return key
        return key

    def _signal_used(self, snap, side):
        if not self.ONE_ENTRY_PER_SIGNAL:
            return False
        key = self._keyed(snap.get("signal_key"), side)
        return bool(key) and key in self.used_signals

    def _setup_used(self, snap, side):
        key = self._keyed(snap.get("setup_key"), side)
        return bool(key) and key in self.used_setups

    def _bar_index(self, snap):
        if snap.get("bar_index") is None:
            return 0
        try:
            return int(snap.get("bar_index"))
        except (TypeError, ValueError):
            return 0

    def _crossover_window(self):
        # A runtime override of the new name wins. The legacy name still
        # works when a saved config has not been updated yet.
        if "CROSSOVER_VALID_BARS" in self.__dict__:
            return int(self.__dict__["CROSSOVER_VALID_BARS"])
        if "MAX_CROSSOVER_AGE_BARS" in self.__dict__:
            return int(self.__dict__["MAX_CROSSOVER_AGE_BARS"])
        return int(self.CROSSOVER_VALID_BARS)

    def _clear_trend_memory(self):
        self._trend_side = None
        self._continuation_entries = 0
        self._continuation_cooldown_until = -1
        self._crossover_taken = False
        self._crossover_taken_side = None
        self._ignore_crossover_before_index = None
        self._last_entry_bar_index = None
        self.crossover_side = None
        self.crossover_bar_index = None
        self.crossover_time = None
        self.crossover_age = None

    def _reset_trend_memory(self, snap=None, previous_side=None):
        if (
            snap is not None
            and previous_side in ("CE", "PE")
            and snap.get("cross_side") == previous_side
            and snap.get("cross_index") is not None
        ):
            self._ignore_crossover_before_index = int(snap["cross_index"])
        self._trend_side = None
        self._continuation_entries = 0
        self._continuation_cooldown_until = -1
        self._crossover_taken = False
        self._crossover_taken_side = None
        self.crossover_side = None
        self.crossover_bar_index = None
        self.crossover_time = None
        self.crossover_age = None

    def _fresh_crossover_side(self, snap):
        side = snap.get("cross_side")
        age = snap.get("cross_age")
        if side not in ("CE", "PE") or age is None:
            return None
        try:
            age = int(age)
        except (TypeError, ValueError):
            return None
        if age < 0 or age > self._crossover_window():
            return None
        cross_index = snap.get("cross_index")
        ignore = self._ignore_crossover_before_index
        if ignore is not None and cross_index is not None and int(cross_index) <= int(ignore):
            return None
        return side

    def _stack_side(self, snap):
        ema5 = self._float_or_none(snap.get("ema5"))
        ema8 = self._float_or_none(snap.get("ema8"))
        ema21 = self._float_or_none(snap.get("ema21"))
        if None in (ema5, ema8, ema21):
            return None
        if ema5 > ema8 > ema21:
            return "CE"
        if ema5 < ema8 < ema21:
            return "PE"
        return None

    def _strong_opposite(self, snap, side):
        close = self._float_or_none(snap.get("close"))
        open_ = self._float_or_none(snap.get("open"))
        ema21 = self._float_or_none(snap.get("ema21"))
        if None in (close, open_, ema21):
            return False
        ratio = candle_body_ratio(snap)
        if ratio is None or ratio < float(self.MIN_BODY_RATIO):
            return False
        if side == "CE":
            return close < open_ and close < ema21
        if side == "PE":
            return close > open_ and close > ema21
        return False

    def _trend_invalid(self, snap, side):
        ema5 = self._float_or_none(snap.get("ema5"))
        ema8 = self._float_or_none(snap.get("ema8"))
        ema21 = self._float_or_none(snap.get("ema21"))
        if None in (ema5, ema8, ema21):
            return True
        if side == "CE" and (ema5 <= ema8 or ema8 <= ema21):
            return True
        if side == "PE" and (ema5 >= ema8 or ema8 >= ema21):
            return True
        return self._strong_opposite(snap, side)

    def _sync_trend_state(self, snap):
        stacked = self._stack_side(snap)
        if self._trend_side is not None:
            invalid = self._trend_invalid(snap, self._trend_side)
            flipped = stacked is not None and stacked != self._trend_side
            if invalid or flipped:
                self._reset_trend_memory(snap, self._trend_side)
        if stacked is not None and self._trend_side is None:
            self._trend_side = stacked
        fresh = self._fresh_crossover_side(snap)
        if fresh:
            self.crossover_side = fresh
            self.crossover_bar_index = snap.get("cross_index")
            self.crossover_time = snap.get("cross_time")
            self.crossover_age = snap.get("cross_age")

    def _pullback_from_snap(self, snap):
        level = self._float_or_none(snap.get("pullback_ema"))
        if level is not None:
            return level
        return self._float_or_none(snap.get("ema8"))

    def _directional_close(self, snap, side):
        close = self._float_or_none(snap.get("close"))
        open_ = self._float_or_none(snap.get("open"))
        if close is None or open_ is None:
            return False
        if side == "CE":
            return close > open_
        return close < open_

    def _breakout_trigger(self, snap, side):
        """New continuation break of the previous candle, with a directional close."""
        close = self._float_or_none(snap.get("close"))
        if close is None or not self._directional_close(snap, side):
            return False
        if side == "CE":
            prev = self._float_or_none(snap.get("prev_high"))
            return prev is not None and close > prev
        prev = self._float_or_none(snap.get("prev_low"))
        return prev is not None and close < prev

    def _pullback_trigger(self, snap, side):
        """EMA pullback that rejects and closes back through EMA5."""
        if self._stack_side(snap) != side or not self._directional_close(snap, side):
            return False
        close = self._float_or_none(snap.get("close"))
        ema5 = self._float_or_none(snap.get("ema5"))
        level = self._pullback_from_snap(snap)
        if None in (close, ema5, level):
            return False
        atr = self._float_or_none(snap.get("atr"))
        buffer = float(atr) * float(self.PULLBACK_APPROACH_ATR) if atr and atr > 0 else 0.0
        if side == "CE":
            low = self._float_or_none(snap.get("low"))
            if low is None:
                return False
            return low <= level + buffer and close > ema5
        high = self._float_or_none(snap.get("high"))
        if high is None:
            return False
        return high >= level - buffer and close < ema5

    def _trigger_kind(self, snap, side):
        breakout = self._breakout_trigger(snap, side)
        pullback = self._pullback_trigger(snap, side)
        if breakout and pullback:
            return "breakout+pullback"
        if breakout:
            return "breakout"
        if pullback:
            return "pullback"
        return None

    def _opening_range_break(self, snap, side):
        if not self.ALLOW_OR_BREAKOUT_BONUS or not self._opening_range_on():
            return False
        if not snap.get("opening_range_ready"):
            return False
        close = self._float_or_none(snap.get("close"))
        if close is None:
            return False
        if side == "CE":
            level = self._float_or_none(snap.get("opening_range_high"))
            return level is not None and close > level
        level = self._float_or_none(snap.get("opening_range_low"))
        return level is not None and close < level

    def _adx_state(self, adx):
        if adx is None:
            return "unavailable"
        if adx >= float(self.ADX_MIN):
            return "trending"
        if adx < float(self.ADX_WEAK):
            return "choppy"
        return "neutral"

    def _extension_state(self, close, ema_level, atr):
        if close is None or ema_level is None:
            return None, not self.ENABLE_EXTENSION_FILTER
        distance = abs(close - ema_level)
        if atr is not None and atr > 0:
            ratio = distance / float(atr)
            ok = ratio <= float(self.MAX_EXTENSION_ATR)
        else:
            ratio = None
            ok = False
        if not self.ENABLE_EXTENSION_FILTER:
            ok = True
        return ratio, ok

    def _score_side(self, snap, side):
        close = self._float_or_none(snap.get("close"))
        ema5 = self._float_or_none(snap.get("ema5"))
        ema8 = self._float_or_none(snap.get("ema8"))
        ema21 = self._float_or_none(snap.get("ema21"))
        ema5_prev = self._float_or_none(snap.get("ema5_prev"))
        ema8_prev = self._float_or_none(snap.get("ema8_prev"))
        atr = self._float_or_none(snap.get("atr"))
        vwap = self._float_or_none(snap.get("vwap"))
        adx = self._float_or_none(snap.get("adx"))

        if side == "CE":
            fast_vs_mid = ema5 is not None and ema8 is not None and ema5 > ema8
            mid_vs_slow = ema8 is not None and ema21 is not None and ema8 > ema21
        else:
            fast_vs_mid = ema5 is not None and ema8 is not None and ema5 < ema8
            mid_vs_slow = ema8 is not None and ema21 is not None and ema8 < ema21
        if not self.ENABLE_EMA_SEPARATION_FILTER:
            mid_vs_slow = True

        separation_ok = False
        if None not in (ema8, ema21):
            distance = abs(ema8 - ema21)
            if atr is not None and atr > 0:
                separation_ok = (distance / atr) >= float(self.MIN_EMA_SEPARATION_ATR)
            elif ema21:
                separation_ok = (distance / ema21 * 100.0) >= float(self.FALLBACK_SEPARATION_PCT)

        if not self.ENABLE_EMA_SLOPE_FILTER:
            fast_slope = True
            mid_slope = True
        elif None in (ema5, ema8, ema5_prev, ema8_prev):
            fast_slope = False
            mid_slope = False
        elif side == "CE":
            fast_slope = ema5 > ema5_prev
            mid_slope = ema8 >= ema8_prev
        else:
            fast_slope = ema5 < ema5_prev
            mid_slope = ema8 <= ema8_prev

        if not self._vwap_on():
            vwap_ok = True
        elif vwap is None or close is None:
            vwap_ok = False
        elif side == "CE":
            vwap_ok = close > vwap
        else:
            vwap_ok = close < vwap

        adx_state = self._adx_state(adx)
        if not self.ENABLE_CANDLE_FILTER:
            candle_ok = True
        else:
            candle_ok = self._directional_close(snap, side)

        trigger_kind = self._trigger_kind(snap, side)
        extension_ratio, extension_ok = self._extension_state(
            close, self._pullback_from_snap(snap), atr,
        )
        checks = {
            "ema5_vs_ema8": fast_vs_mid,
            "ema_separation": (mid_vs_slow and separation_ok) if self.ENABLE_EMA_SEPARATION_FILTER else True,
            "ema_alignment": fast_vs_mid and mid_vs_slow,
            "ema5_slope": fast_slope,
            "ema8_slope": mid_slope,
            "ema_slope": fast_slope and mid_slope,
            "vwap": vwap_ok,
            "adx": adx_state == "trending",
            "candle_strength": candle_ok,
            "continuation_trigger": trigger_kind is not None,
            "opening_range_break": self._opening_range_break(snap, side),
            "extension_ok": extension_ok,
            "extension": extension_ok,
            "ema_crossover": self._fresh_crossover_side(snap) == side,
        }
        score = sum(1 for key, _label in SCORE_COMPONENTS if checks.get(key))
        if checks["ema_crossover"]:
            score += 2
        score = min(score, self.TREND_SCORE_MAX)
        missing = [label for key, label in SCORE_COMPONENTS if not checks.get(key)]
        return {
            "score": score,
            "max_score": self.TREND_SCORE_MAX,
            "checks": checks,
            "missing": missing,
            "trigger_kind": trigger_kind,
            "extension_ratio": extension_ratio,
            "extension_ok": extension_ok,
            "adx_state": adx_state,
        }

    def _analyze(self, snap):
        self._sync_trend_state(snap)
        packs = {
            "CE": self._score_side(snap, "CE"),
            "PE": self._score_side(snap, "PE"),
        }
        fresh = self._fresh_crossover_side(snap)
        trend = self._stack_side(snap)
        display_side = fresh or trend
        if display_side not in ("CE", "PE"):
            if packs["CE"]["score"] == 0 and packs["PE"]["score"] == 0:
                display_side = None
            elif packs["CE"]["score"] >= packs["PE"]["score"]:
                display_side = "CE"
            else:
                display_side = "PE"
        return {
            "packs": packs,
            "fresh": fresh,
            "trend": trend,
            "display_side": display_side,
            "display": packs.get(display_side) if display_side in ("CE", "PE") else None,
        }

    def _watch_decision(self, analysis, blocked):
        pack = analysis.get("display") or {}
        return {
            "side": None,
            "mode": None,
            "blocked": blocked,
            "checks": pack.get("checks") or {},
            "label": analysis.get("display_side"),
            "score": pack.get("score"),
            "max_score": pack.get("max_score") or self.TREND_SCORE_MAX,
            "missing": [],
            "notes": [],
            "trigger_kind": pack.get("trigger_kind"),
            "extension_ratio": pack.get("extension_ratio"),
            "adx_state": pack.get("adx_state"),
            "continuation_entries": self._continuation_entries,
        }

    def _cooldown_active(self, snap):
        return self._bar_index(snap) <= int(self._continuation_cooldown_until)

    def _same_bar_locked(self, snap):
        if self._last_entry_bar_index is None or snap.get("bar_index") is None:
            return False
        return self._bar_index(snap) == int(self._last_entry_bar_index)

    def _note_continuation_entry(self, snap):
        self._continuation_entries += 1
        self._continuation_cooldown_until = self._bar_index(snap) + int(self.CONTINUATION_COOLDOWN_BARS)
        self._last_entry_bar_index = self._bar_index(snap)

    def _note_crossover_entry(self, snap, side):
        self._crossover_taken = True
        self._crossover_taken_side = side
        self._last_entry_bar_index = self._bar_index(snap)

    def _with_signal_flags(self, snap, side, pack):
        checks = dict(pack["checks"])
        if self._signal_used(snap, side) or (
            self._setup_used(snap, side) and self._fresh_crossover_side(snap) == side
        ):
            checks["ema_crossover"] = False
        cloned = dict(pack)
        cloned["checks"] = checks
        cloned["missing"] = [label for key, label in SCORE_COMPONENTS if not checks.get(key)]
        return cloned

    def _crossover_blocked(self, snap, side):
        if self._signal_used(snap, side) or self._setup_used(snap, side):
            return True
        if self._crossover_taken and self._crossover_taken_side == side:
            return True
        if self._continuation_entries > 0 and self._trend_side == side:
            return True
        return False

    def _crossover_block_note(self, snap, side):
        if self._signal_used(snap, side):
            return "duplicate signal"
        if self._setup_used(snap, side):
            return "crossover setup already used"
        if self._crossover_taken and self._crossover_taken_side == side:
            return "crossover entry already taken for this trend"
        if self._continuation_entries > 0 and self._trend_side == side:
            return "continuation already used this trend, crossover window not reopened"
        return "crossover setup blocked"

    def _crossover_score(self, checks):
        """Crossover score. A missing continuation trigger is not a penalty."""
        excluded = {"continuation_trigger"}
        score = sum(
            1
            for key, _label in SCORE_COMPONENTS
            if key not in excluded and checks.get(key)
        )
        if checks.get("ema_crossover"):
            score += 2
        return min(score, self.TREND_SCORE_MAX)

    def _crossover_failures(self, pack):
        notes = []
        minimum = int(self.MIN_TREND_SCORE)
        crossover_score = self._crossover_score(pack["checks"])
        if crossover_score < minimum:
            notes.append(
                "crossover score %d/%d below minimum %d"
                % (crossover_score, pack["max_score"], minimum)
            )
        if not pack["checks"].get("extension_ok"):
            notes.append(self._extension_note(pack))
            notes.append("extended — wait for a pullback instead of chasing")
        return notes

    def _continuation_failures(self, snap, side, pack):
        failures = []
        minimum = int(self.MIN_TREND_SCORE)
        if not pack.get("trigger_kind"):
            failures.append("continuation_trigger=false")
        if pack["score"] < minimum:
            failures.append(
                "score %d/%d below minimum %d"
                % (pack["score"], pack["max_score"], minimum)
            )
        if not pack.get("extension_ok"):
            failures.append(self._extension_note(pack))
            failures.append("extended — wait for a pullback instead of chasing")
        if pack.get("adx_state") != "trending":
            failures.append(self._adx_note(snap, pack))
        if self._cooldown_active(snap):
            failures.append(
                "continuation cooldown active (%d bars)"
                % int(self.CONTINUATION_COOLDOWN_BARS)
            )
        if self._continuation_entries >= int(self.MAX_CONTINUATION_ENTRIES_PER_TREND):
            failures.append(
                "continuation_entries=%d/%d"
                % (self._continuation_entries, int(self.MAX_CONTINUATION_ENTRIES_PER_TREND))
            )
        if self._signal_used(snap, side):
            failures.append("duplicate signal")
        return failures

    def _stale_crossover_note(self, snap):
        side = snap.get("cross_side")
        age = snap.get("cross_age")
        window = self._crossover_window()
        if side not in ("CE", "PE") or age is None:
            return "no fresh EMA5/EMA8 crossover inside %d bars — checked continuation" % window
        try:
            age_value = int(age)
        except (TypeError, ValueError):
            age_value = None
        if age_value is not None and age_value > window:
            return (
                "crossover %s age %s is outside the %d-bar window — checked continuation"
                % (side, age, window)
            )
        return "crossover %s is not an active setup — checked continuation" % side

    def _extension_note(self, pack):
        ratio = None if not pack else pack.get("extension_ratio")
        if ratio is None:
            return "extension_ratio=na extension_limit=%.2f" % float(self.MAX_EXTENSION_ATR)
        return "extension_ratio=%.2f extension_limit=%.2f" % (
            float(ratio), float(self.MAX_EXTENSION_ATR),
        )

    def _adx_note(self, snap, pack):
        state = pack.get("adx_state") if pack else "unavailable"
        return "ADX %s state=%s minimum=%.1f" % (
            self._num(snap.get("adx"), 1), state, float(self.ADX_MIN),
        )

    def _approved(self, side, mode, pack, entries_before):
        return {
            "side": side,
            "mode": mode,
            "blocked": None,
            "checks": pack["checks"],
            "label": side,
            "score": pack["score"],
            "max_score": pack["max_score"],
            "missing": [],
            "notes": [],
            "trigger_kind": pack.get("trigger_kind"),
            "extension_ratio": pack.get("extension_ratio"),
            "adx_state": pack.get("adx_state"),
            "continuation_entries": entries_before,
        }

    def _rejected(self, side, pack, notes):
        pack = pack or {}
        checks = pack.get("checks") or {}
        trigger = pack.get("trigger_kind")
        context = []
        if side in ("CE", "PE"):
            context.append("trend=%s" % _yn(checks.get("ema_alignment")))
        context.append("continuation_trigger=%s" % (trigger or "false"))
        context.append(self._extension_note(pack))
        merged = []
        for note in list(notes or []) + context:
            if note and note not in merged:
                merged.append(note)
        return {
            "side": None,
            "mode": None,
            "blocked": "filters",
            "checks": checks,
            "label": side if side in ("CE", "PE") else None,
            "score": pack.get("score"),
            "max_score": pack.get("max_score") or self.TREND_SCORE_MAX,
            "missing": pack.get("missing") or [],
            "notes": merged,
            "trigger_kind": trigger,
            "extension_ratio": pack.get("extension_ratio"),
            "adx_state": pack.get("adx_state"),
            "continuation_entries": self._continuation_entries,
        }

    def _accept(self, snap, side, mode, pack):
        if mode == "continuation":
            self._note_continuation_entry(snap)
        else:
            self._note_crossover_entry(snap, side)
        return self._approved(side, mode, pack, self._continuation_entries)

    def _pick_entry(self, snap, analysis):
        if self._same_bar_locked(snap):
            side = self._stack_side(snap) or analysis.get("fresh")
            pack = analysis["packs"].get(side) if side in ("CE", "PE") else analysis.get("display")
            return self._rejected(side, pack, ["entry already taken on this bar"])

        fresh = analysis.get("fresh")
        crossover_notes = []
        if fresh:
            pack = self._with_signal_flags(snap, fresh, analysis["packs"][fresh])
            if self._crossover_blocked(snap, fresh):
                crossover_notes.append(self._crossover_block_note(snap, fresh))
            else:
                failures = self._crossover_failures(pack)
                if not failures:
                    return self._accept(snap, fresh, "crossover", pack)
                crossover_notes.extend(failures)
        else:
            crossover_notes.append(self._stale_crossover_note(snap))

        trend = self._stack_side(snap)
        if trend:
            pack = self._with_signal_flags(snap, trend, analysis["packs"][trend])
            failures = self._continuation_failures(snap, trend, pack)
            if not failures:
                return self._accept(snap, trend, "continuation", pack)
            return self._rejected(trend, pack, crossover_notes + failures)

        label = fresh if fresh in ("CE", "PE") else None
        pack = analysis["packs"].get(label) if label else None
        if pack is None:
            ce_score = analysis["packs"]["CE"]["score"]
            pe_score = analysis["packs"]["PE"]["score"]
            pack = analysis["packs"]["CE" if ce_score >= pe_score else "PE"]
        elif label:
            pack = self._with_signal_flags(snap, label, pack)
        notes = list(crossover_notes)
        if self._stack_side(snap) != "CE":
            notes.append("no bullish trend")
        if self._stack_side(snap) != "PE":
            notes.append("no bearish trend")
        notes.append(
            "EMA5=%s EMA8=%s EMA21=%s"
            % (self._num(snap.get("ema5")), self._num(snap.get("ema8")), self._num(snap.get("ema21")))
        )
        return self._rejected(label, pack, notes)

    def _position_view(self, snap):
        return self._watch_decision(self._analyze(snap), "position_open")

    def runner_exit_signal(self, side, close, ema5, ema8, prev_high, prev_low):
        """Confirmed 5-minute runner exit. A bare EMA5/EMA8 touch is not enough."""
        mode = str(self.RUNNER_TRAILING_MODE or "EMA8").upper()
        if mode == "PREVIOUS_CANDLE":
            if side == "CE":
                return prev_low is not None and float(close) < float(prev_low)
            if side == "PE":
                return prev_high is not None and float(close) > float(prev_high)
            return False
        if None in (close, ema5, ema8):
            return False
        if side == "CE":
            return float(close) < float(ema8) and float(ema5) < float(ema8)
        if side == "PE":
            return float(close) > float(ema8) and float(ema5) > float(ema8)
        return False

    def _scan_clock(self, snap):
        if snap.get("time"):
            return str(snap["time"])[:5]
        if self._now and self._now.get("time"):
            return str(self._now["time"])[:5]
        hhmm = snap.get("bar_hhmm", snap.get("hhmm"))
        if hhmm is None:
            return ""
        hhmm = int(hhmm)
        return "%02d:%02d" % (hhmm // 100, hhmm % 100)

    def _crossover_status(self, snap):
        side = snap.get("cross_side") or "none"
        age = snap.get("cross_age")
        window = self._crossover_window()
        if side == "none" or age is None:
            return "crossover=none age=na window=%d" % window
        fresh = self._fresh_crossover_side(snap)
        try:
            age_value = int(age)
        except (TypeError, ValueError):
            age_value = None
        if fresh:
            state = "valid"
        elif age_value is not None and age_value > window:
            state = "expired"
        else:
            state = "invalidated"
        return "crossover=%s age=%s window=%d (%s)" % (side, age, window, state)

    def _risk_text(self, code, snap):
        if code == "session_time":
            return "outside entry window %s-%s" % (self.ENTRY_START_TIME, self.ENTRY_END_TIME)
        if code == "position_open":
            return "position already open — managing the existing trade"
        if code == "pending_order":
            return "order still pending"
        if code == "daily_loss_limit":
            return "daily loss limit reached"
        if code == "max_trades":
            return "max trades %d/%d" % (
                int(snap.get("trades_today") or 0), int(self.MAX_TRADES_PER_DAY),
            )
        if code == "loss_streak_cooldown":
            return "loss-streak cooldown"
        if code == "stop_loss_cooldown":
            return "stop-loss cooldown"
        return str(code)

    def _format_checks(self, checks):
        order = (
            "ema_alignment",
            "ema5_vs_ema8",
            "ema_separation",
            "ema5_slope",
            "ema8_slope",
            "ema_slope",
            "vwap",
            "adx",
            "candle_strength",
            "continuation_trigger",
            "opening_range_break",
            "extension_ok",
        )
        return "\n".join(
            "%s=%s" % (name, _yn(checks[name])) for name in order if name in checks
        )

    def _format_rejection(self, decision):
        label = decision.get("label")
        lines = ["REJECT %s:" % label] if label in ("CE", "PE") else ["REJECT:"]
        if decision.get("score") is not None:
            lines.append(
                "score=%d/%d" % (
                    int(decision["score"]),
                    int(decision.get("max_score") or self.TREND_SCORE_MAX),
                )
            )
        missing = decision.get("missing") or []
        if missing:
            lines.append("missing:")
            for item in missing:
                lines.append("- %s" % item)
        seen = set()
        for note in decision.get("notes") or []:
            if note and note not in seen:
                seen.add(note)
                lines.append(note)
        if len(lines) == 1:
            lines.append("no bullish or bearish setup")
        return "\n".join(lines)

    def _format_report(self, snap, decision):
        decision = decision or {}
        label = decision.get("label")
        if label not in ("CE", "PE"):
            label = self._trend_side or self._stack_side(snap)
        trend_name = label if label in ("CE", "PE") else "FLAT"
        checks = decision.get("checks") or {}
        trigger = decision.get("trigger_kind") or (
            "true" if checks.get("continuation_trigger") else "false"
        )
        entries = decision.get("continuation_entries", self._continuation_entries)
        lines = [
            "SCAN %s" % self._scan_clock(snap),
            "%s trend:" % trend_name,
            "close=%s EMA5=%s EMA8=%s EMA21=%s VWAP=%s ATR=%s ADX=%s" % (
                self._num(snap.get("close")),
                self._num(snap.get("ema5")),
                self._num(snap.get("ema8")),
                self._num(snap.get("ema21")),
                self._num(snap.get("vwap")),
                self._num(snap.get("atr")),
                self._num(snap.get("adx"), 1),
            ),
            self._crossover_status(snap),
            "trend=%s extension_ratio=%s continuation_trigger=%s opening_range_break=%s continuation_entries=%d/%d cooldown=%s" % (
                trend_name if trend_name != "FLAT" else "none",
                self._num(decision.get("extension_ratio")),
                trigger,
                _yn(bool(checks.get("opening_range_break"))),
                int(entries),
                int(self.MAX_CONTINUATION_ENTRIES_PER_TREND),
                _yn(self._cooldown_active(snap)),
            ),
        ]
        rendered = self._format_checks(checks)
        if rendered:
            lines.append(rendered)
        if decision.get("score") is not None:
            lines.append(
                "score=%d/%d" % (
                    int(decision["score"]),
                    int(decision.get("max_score") or self.TREND_SCORE_MAX),
                )
            )
        if decision.get("side"):
            mode = "CROSSOVER" if decision.get("mode") == "crossover" else "CONTINUATION"
            lines.append("%s %s ENTRY APPROVED." % (decision["side"], mode))
        elif decision.get("blocked") and decision.get("blocked") != "filters":
            lines.append("no entry : %s" % self._risk_text(decision["blocked"], snap))
        else:
            lines.append(self._format_rejection(decision))
        return "\n".join(lines)

    def _log_bar(self, ctx, closed, bars):
        ctx.log(
            "bar close O=%.2f H=%.2f L=%.2f C=%.2f"
            % (closed["open"], closed["high"], closed["low"], closed["close"])
        )

    def _exit_stop_loss(self, ctx):
        if not self.opt or self.entry_px is None or self.entry_px <= 0:
            return False
        ltp = ctx.ltp(self.opt["symbol"], self.opt["exchange"])
        if not ltp or ltp <= 0:
            return False
        pnl_pct = (ltp - self.entry_px) / self.entry_px * 100.0
        limit = self._stop_loss_pct()
        if pnl_pct > limit:
            return False
        ctx.log(
            "EXIT %s : stop-loss hit (%.2f%% <= %.2f%%) - placing sell order"
            % (self.side, pnl_pct, limit)
        )
        self._exit_position(ctx, "sl")
        return True

    def _exit_points_target(self, ctx):
        if not self.opt or self.entry_px is None:
            return False
        symbol = self.opt["symbol"]
        exchange = self.opt["exchange"]
        ltp = ctx.ltp(symbol, exchange)
        if not ltp:
            return False
        gain = ltp - self.entry_px
        if gain < self._target_points():
            return False
        total_lots = self._qty(ctx) // self.LOT_SIZE
        exit_lots = total_lots * self._partial_pct() // 100
        if exit_lots < 1:
            ctx.log(
                "EXIT %s : premium gained %.2f points (target %.2f), "
                "too few lots to split - placing sell order"
                % (self.side, gain, self._target_points())
            )
            self._exit_position(ctx, "target")
            return True
        before = self._qty(ctx)
        ctx.log(
            "TARGET %s : premium gained %.2f points (target %.2f) - "
            "selling %d of %d lots (%d%%), rest runs"
            % (self.side, gain, self._target_points(), exit_lots, total_lots, self._partial_pct())
        )
        self._place_order(ctx, "SELL", symbol, exchange, exit_lots, self.LOT_SIZE)
        self._consume_fills(ctx)
        after = self._qty(ctx)
        if after <= 0:
            self._finalize_flat(ctx, "target")
        elif after < before:
            self.phase = "RUNNER"
            ctx.log(
                "runner active | breakeven stop %.2f | trail %s"
                % (self._breakeven_price(), self.RUNNER_TRAILING_MODE)
            )
        else:
            self.phase = "PENDING_PARTIAL"
            self.exit_reason = "target"
            self.qty_at_order = before
            self._defer_resolve = not getattr(ctx, "fills_inline", False)
        return True

    def _breakeven_price(self):
        return float(self.entry_px) + float(self.BREAKEVEN_BUFFER_POINTS or 0.0)

    def _exit_breakeven(self, ctx):
        if not self.opt or self.entry_px is None:
            return False
        ltp = ctx.ltp(self.opt["symbol"], self.opt["exchange"])
        if not ltp or ltp <= 0:
            return False
        stop = self._breakeven_price()
        if ltp > stop:
            return False
        ctx.log(
            "EXIT %s : runner back to breakeven (%.2f <= %.2f) - placing sell order"
            % (self.side, ltp, stop)
        )
        self._exit_position(ctx, "breakeven")
        return True

    def _place_order(self, ctx, action, symbol, exchange, total_lots, lot_size):
        remaining = int(total_lots)
        while remaining > 0:
            chunk_lots = min(remaining, self.MAX_LOTS_PER_ORDER)
            qty = chunk_lots * lot_size
            if action == "BUY":
                ctx.buy(symbol, exchange, qty)
            else:
                ctx.sell(symbol, exchange, qty)
            remaining -= chunk_lots
            ctx.log(
                "%s chunk : %d lots (qty=%d) of %s | %d lots remaining"
                % (action, chunk_lots, qty, symbol, remaining)
            )

    def _exit_position(self, ctx, reason):
        self.exit_reason = reason
        if not self.opt:
            ctx.flatten()
            self._consume_fills(ctx)
            self._reset_trade_state()
            return
        symbol = self.opt["symbol"]
        exchange = self.opt["exchange"]
        qty = self._qty(ctx)
        if qty <= 0:
            self._consume_fills(ctx)
            if self.phase in ("PENDING_EXIT", "FULL", "RUNNER"):
                self._finalize_flat(ctx, reason)
            else:
                self._reset_trade_state()
            return
        lots = qty // self.LOT_SIZE
        remainder = qty % self.LOT_SIZE
        before = qty
        if lots:
            self._place_order(ctx, "SELL", symbol, exchange, lots, self.LOT_SIZE)
        if remainder:
            ctx.log(
                "WARN : position qty %d is not a multiple of lot size %d, "
                "selling remainder %d separately"
                % (qty, self.LOT_SIZE, remainder)
            )
            ctx.sell(symbol, exchange, remainder)
        self._consume_fills(ctx)
        after = self._qty(ctx)
        if after <= 0:
            self._finalize_flat(ctx, reason)
        else:
            self.phase = "PENDING_EXIT"
            self.qty_at_order = before
            self._defer_resolve = not getattr(ctx, "fills_inline", False)

    def _quote_ok(self, ctx, pick, option_type):
        symbol = str(pick.get("symbol") or "")
        if option_type not in symbol.upper():
            ctx.log("option rejected : %s is not a %s contract" % (symbol, option_type))
            return False
        underlying = str(getattr(ctx, "underlying", "") or "")
        if underlying and underlying.upper() not in symbol.upper() and "NIFTY" not in symbol.upper():
            ctx.log("option rejected : %s is not the configured underlying" % symbol)
            return False
        premium = pick.get("ltp")
        if premium is None:
            premium = ctx.ltp(pick["symbol"], pick["exchange"])
        try:
            premium = float(premium or 0.0)
        except (TypeError, ValueError):
            premium = 0.0
        if premium <= 0:
            ctx.log("No usable premium for %s" % symbol)
            return False
        bid = pick.get("bid")
        ask = pick.get("ask")
        if bid is not None and ask is not None:
            try:
                bid_px = float(bid)
                ask_px = float(ask)
            except (TypeError, ValueError):
                bid_px = ask_px = 0.0
            if bid_px <= 0 or ask_px <= 0 or ask_px < bid_px:
                ctx.log("option rejected : %s bid/ask invalid (bid=%s ask=%s)" % (symbol, bid, ask))
                return False
        delta = pick.get("delta")
        if delta is not None:
            try:
                delta_val = float(delta)
            except (TypeError, ValueError):
                delta_val = None
            if delta_val is not None:
                band_ok = 0.55 <= delta_val <= 0.65 if option_type == "CE" else -0.65 <= delta_val <= -0.55
                if not band_ok:
                    ctx.log(
                        "delta %.2f outside preferred band — keeping nearest ITM %s"
                        % (delta_val, symbol)
                    )
        pick["ltp"] = premium
        return True

    def _enter(self, ctx, option_type):
        if self.phase or self._qty(ctx) > 0:
            ctx.log("entry skipped : position or order already active")
            return
        pick = ctx.nearest_itm(
            option_type,
            expiry=self.EXPIRY,
            strike_count=self.OPTION_STRIKE_COUNT,
        )
        if not pick:
            ctx.log(
                "No priced ITM %s found for %s (strike_count=%d); entry skipped."
                % (option_type, self.EXPIRY, self.OPTION_STRIKE_COUNT)
            )
            return
        if not self._quote_ok(ctx, pick, option_type):
            return
        premium = float(pick["ltp"])
        available = ctx.available_cash()
        budget = available * self.CAPITAL_FRACTION
        cost_per_lot = premium * self.LOT_SIZE
        lots = int(budget // cost_per_lot) if cost_per_lot > 0 else 0
        ctx.log(
            "checking capital : available=%.2f budget=%.2f premium=%.2f "
            "cost_per_lot=%.2f -> lots=%d"
            % (available, budget, premium, cost_per_lot, lots)
        )
        if lots < 1:
            ctx.log("Insufficient funds for one lot")
            return
        self.side = option_type
        self.opt = pick
        self.entry_px = None
        self.trade_realized = 0.0
        self._place_order(ctx, "BUY", pick["symbol"], pick["exchange"], lots, self.LOT_SIZE)
        ctx.subscribe(pick["symbol"], pick["exchange"])
        self._consume_fills(ctx)
        qty = self._qty(ctx)
        avg = self._avg(ctx)
        if qty > 0 and avg and float(avg) > 0:
            self._confirm_entry(ctx, avg, qty)
        elif getattr(ctx, "fills_inline", False):
            ctx.log("entry not filled — order produced no position, trade not counted")
            self._reset_trade_state()
        else:
            self.phase = "PENDING_FILL"
            self._defer_resolve = True
            ctx.log(
                "ENTRY SUBMITTED %s | Symbol=%s | Strike=%s | quote=%.2f | lots=%d | waiting for fill"
                % (option_type, pick["symbol"], pick.get("strike"), premium, lots)
            )

    def on_stop(self, ctx):
        ctx.log("Strategy stopped - closing positions")
        self._now = ctx.now_ist()
        self._exit_position(ctx, "stop")
        self._reset_trade_state()
