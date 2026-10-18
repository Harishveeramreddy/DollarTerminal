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


class Strategy:
    """
    Selective NIFTY 5-minute EMA trend strategy.

    Futures (current month, 5-minute closes) generate the signal.
    Execution buys the nearest ITM weekly option.

    A CE or PE is bought only when the session window, opening range,
    EMA alignment, a fresh EMA5/EMA8 cross (or a short continuation),
    slope, ATR separation, VWAP, candle strength, and extension all
    agree, and the daily risk limits allow it.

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
    # Flat EMA21 is rejected. Set False to allow a non-decreasing EMA21.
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

    MIN_EMA_SEPARATION_ATR = 0.10
    FALLBACK_SEPARATION_PCT = 0.02
    MIN_BODY_RATIO = 0.40
    MAX_EXTENSION_ATR = 0.50
    MAX_CROSSOVER_AGE_BARS = 2

    OPTION_STOP_LOSS_PERCENT = 10.0
    STOP_LOSS_PCT = -10.0
    TARGET_POINTS = 10.0
    POINTS_TARGET = 10.0
    PARTIAL_EXIT_PERCENT = 50
    PARTIAL_EXIT_PCT = 50

    BREAKEVEN_AFTER_TARGET = True
    BREAKEVEN_BUFFER_POINTS = 0.0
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
        known = {name for name in dir(self) if name.isupper()}
        applied = []
        for key, value in params.items():
            if key in known:
                setattr(self, key, value)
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

        needed = max(int(self.EMA_SLOPE_LOOKBACK), int(self.MAX_CROSSOVER_AGE_BARS)) + 2
        if len(ema5) < needed or ema5[-1] is None or ema8[-1] is None or ema21[-1] is None:
            ctx.log("checking data : EMA values still warming up")
            return

        candle = bars[-1]
        session_day = clock_from_ts(bar_open_ts(candle))
        session_day = session_day["date"] if session_day else self._day
        or_levels = opening_range_levels(
            bars, self._or_start_hhmm(), self._or_end_hhmm(), session_day,
        )
        cross_side, cross_age = recent_ema_cross(ema5, ema8, int(self.MAX_CROSSOVER_AGE_BARS))
        cross_index = None if cross_age is None else len(bars) - 1 - cross_age
        cross_ts = bar_open_ts(bars[cross_index]) if cross_index is not None else None
        signal_ts = bar_open_ts(candle)

        lookback = int(self.EMA_SLOPE_LOOKBACK)
        snap = {
            "hhmm": self._now["hhmm"],
            "bar_hhmm": clock_from_ts(signal_ts)["hhmm"] if clock_from_ts(signal_ts) else self._now["hhmm"],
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
            "ema5_prev": ema5[-1 - lookback],
            "ema8_prev": ema8[-1 - lookback],
            "ema21_prev": ema21[-1 - lookback],
            "cross_side": cross_side,
            "cross_age": cross_age,
            "atr": atr_series[-1] if atr_series else None,
            "vwap": vwap_series[-1] if vwap_series else None,
            "prev_high": float(bars[-2]["high"]) if len(bars) > 1 else None,
            "prev_low": float(bars[-2]["low"]) if len(bars) > 1 else None,
            "signal_key": "%s|%s|%%s" % (self.fut["symbol"], signal_ts),
            "setup_key": None if cross_ts is None else "%s|%s|%%s" % (self.fut["symbol"], cross_ts),
        }

        self._log_scan(ctx, snap, candle)

        if self.phase == "RUNNER" and self._qty(ctx) > 0:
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
            return

        decision = self.decide(snap)
        if not decision["side"]:
            if decision.get("blocked") == "filters":
                ctx.log(self._format_rejection(decision))
            elif decision.get("blocked"):
                ctx.log("no entry : %s" % decision["blocked"])
            return

        side = decision["side"]
        signal_key = snap["signal_key"] % side
        setup_key = (snap["setup_key"] % side) if snap["setup_key"] else signal_key
        if self.ONE_ENTRY_PER_SIGNAL and signal_key in self.used_signals:
            ctx.log("no entry : duplicate signal %s" % signal_key)
            return
        if setup_key in self.used_setups:
            ctx.log("no entry : crossover setup already used %s" % setup_key)
            return
        self.used_signals.add(signal_key)
        self.used_setups.add(setup_key)
        self._enter(ctx, side)

    def decide(self, snap):
        """Return ``{"side": "CE"|"PE"|None, "blocked": reason, "checks": {...}}``."""
        blocked = self._risk_block(snap)
        if blocked:
            return {"side": None, "blocked": blocked, "checks": {}}

        ce_checks = self._side_checks(snap, "CE")
        pe_checks = self._side_checks(snap, "PE")
        if all(ce_checks.values()):
            return {"side": "CE", "blocked": None, "checks": ce_checks}
        if all(pe_checks.values()):
            return {"side": "PE", "blocked": None, "checks": pe_checks}

        # Explain the side the EMA cross was pointing at, otherwise both.
        if snap.get("cross_side") == "PE":
            return {"side": None, "blocked": "filters", "checks": pe_checks, "label": "PE"}
        if snap.get("cross_side") == "CE":
            return {"side": None, "blocked": "filters", "checks": ce_checks, "label": "CE"}
        return {
            "side": None,
            "blocked": "filters",
            "checks": {},
            "label": None,
        }

    def _risk_block(self, snap):
        hhmm = int(snap["hhmm"])
        bar_hhmm = int(snap.get("bar_hhmm") if snap.get("bar_hhmm") is not None else hhmm)
        if hhmm < self._entry_start_hhmm() or bar_hhmm < self._entry_start_hhmm():
            return "session_time"
        if hhmm > self._entry_end_hhmm() or bar_hhmm > self._entry_end_hhmm():
            return "session_time"
        if snap.get("has_position"):
            return "position_open"
        if snap.get("pending_order"):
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

    def _side_checks(self, snap, side):
        close = float(snap["close"])
        open_ = float(snap["open"])
        high = float(snap["high"])
        low = float(snap["low"])
        ema5 = snap.get("ema5")
        ema8 = snap.get("ema8")
        ema21 = snap.get("ema21")
        ema5_prev = snap.get("ema5_prev")
        ema8_prev = snap.get("ema8_prev")
        ema21_prev = snap.get("ema21_prev")
        checks = {}

        if self._opening_range_on():
            ready = bool(snap.get("opening_range_ready"))
            if side == "CE":
                level = snap.get("opening_range_high")
                checks["opening_range_break"] = bool(
                    ready and level is not None and close > float(level)
                )
            else:
                level = snap.get("opening_range_low")
                checks["opening_range_break"] = bool(
                    ready and level is not None and close < float(level)
                )
        else:
            checks["opening_range_break"] = True

        if None in (ema5, ema8, ema21):
            checks["ema_alignment"] = False
        elif side == "CE":
            checks["ema_alignment"] = ema5 > ema8 > ema21
        else:
            checks["ema_alignment"] = ema5 < ema8 < ema21

        cross_ok = snap.get("cross_side") == side and snap.get("cross_age") is not None
        if cross_ok and int(snap["cross_age"]) > int(self.MAX_CROSSOVER_AGE_BARS):
            cross_ok = False
        signal_key = snap.get("signal_key")
        setup_key = snap.get("setup_key")
        if isinstance(signal_key, str) and "%s" in signal_key:
            signal_key = signal_key % side
        if isinstance(setup_key, str) and "%s" in setup_key:
            setup_key = setup_key % side
        if self.ONE_ENTRY_PER_SIGNAL and signal_key and signal_key in self.used_signals:
            cross_ok = False
        if setup_key and setup_key in self.used_setups:
            cross_ok = False
        checks["ema_crossover"] = bool(cross_ok)

        if self.ENABLE_EMA_SLOPE_FILTER:
            checks["ema_slope"] = self._slope_ok(side, ema5, ema8, ema21, ema5_prev, ema8_prev, ema21_prev)
        else:
            checks["ema_slope"] = True

        if self.ENABLE_EMA_SEPARATION_FILTER:
            checks["ema_separation"] = self._separation_ok(side, close, ema5, ema8, ema21, snap.get("atr"))
        else:
            checks["ema_separation"] = True

        if self._vwap_on():
            vwap = snap.get("vwap")
            if vwap is None:
                checks["vwap"] = False
            elif side == "CE":
                checks["vwap"] = close > float(vwap)
            else:
                checks["vwap"] = close < float(vwap)
        else:
            checks["vwap"] = True

        if self.ENABLE_CANDLE_FILTER:
            ratio = candle_body_ratio({"open": open_, "high": high, "low": low, "close": close})
            if ratio is None:
                checks["candle_strength"] = False
            elif side == "CE":
                checks["candle_strength"] = close > open_ and ratio >= float(self.MIN_BODY_RATIO)
            else:
                checks["candle_strength"] = close < open_ and ratio >= float(self.MIN_BODY_RATIO)
        else:
            checks["candle_strength"] = True

        if self.ENABLE_EXTENSION_FILTER:
            checks["extension"] = self._extension_ok(close, ema5, snap.get("atr"))
        else:
            checks["extension"] = True

        return checks

    def _slope_ok(self, side, ema5, ema8, ema21, ema5_prev, ema8_prev, ema21_prev):
        if None in (ema5, ema8, ema21, ema5_prev, ema8_prev, ema21_prev):
            return False
        if side == "CE":
            ema21_ok = ema21 > ema21_prev if self.EMA21_SLOPE_STRICT else ema21 >= ema21_prev
            return ema5 > ema5_prev and ema8 > ema8_prev and ema21_ok
        ema21_ok = ema21 < ema21_prev if self.EMA21_SLOPE_STRICT else ema21 <= ema21_prev
        return ema5 < ema5_prev and ema8 < ema8_prev and ema21_ok

    def _separation_threshold(self, price, atr):
        if atr is not None and float(atr) > 0:
            return float(self.MIN_EMA_SEPARATION_ATR) * float(atr)
        return float(price) * float(self.FALLBACK_SEPARATION_PCT) / 100.0

    def _separation_ok(self, side, price, ema5, ema8, ema21, atr):
        if None in (ema5, ema8, ema21):
            return False
        gap = self._separation_threshold(price, atr)
        if side == "CE":
            return (ema5 - ema8) >= gap and (ema8 - ema21) >= gap
        return (ema8 - ema5) >= gap and (ema21 - ema8) >= gap

    def _extension_ok(self, close, ema5, atr):
        if ema5 is None:
            return False
        distance = abs(float(close) - float(ema5))
        if atr is not None and float(atr) > 0:
            limit = float(self.MAX_EXTENSION_ATR) * float(atr)
        else:
            limit = float(close) * float(self.FALLBACK_SEPARATION_PCT) / 100.0
        return distance <= limit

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

    def _format_rejection(self, decision):
        label = decision.get("label") or "SETUP"
        checks = decision.get("checks") or {}
        if not checks:
            return "%s rejected: no fresh EMA5/EMA8 crossover inside %d bars" % (
                label, int(self.MAX_CROSSOVER_AGE_BARS),
            )
        parts = " ".join("%s=%s" % (name, "true" if flag else "false") for name, flag in checks.items())
        return "%s rejected: %s" % (label, parts)

    def _log_bar(self, ctx, closed, bars):
        ctx.log(
            "bar close O=%.2f H=%.2f L=%.2f C=%.2f"
            % (closed["open"], closed["high"], closed["low"], closed["close"])
        )

    def _log_scan(self, ctx, snap, candle):
        def num(value):
            return "na" if value is None else "%.2f" % float(value)

        ratio = candle_body_ratio(candle)
        ctx.log(
            "scan %s fut O=%.2f H=%.2f L=%.2f C=%.2f EMA5=%s EMA8=%s EMA21=%s "
            "VWAP=%s ATR=%s ORH=%s ORL=%s body=%s cross=%s age=%s "
            "pos=%s cooldown=%s trades=%d losses=%d day_pnl=%.2f"
            % (
                self._now["time"] if self._now else "",
                snap["open"], snap["high"], snap["low"], snap["close"],
                num(snap.get("ema5")), num(snap.get("ema8")), num(snap.get("ema21")),
                num(snap.get("vwap")), num(snap.get("atr")),
                num(snap.get("opening_range_high")), num(snap.get("opening_range_low")),
                num(ratio),
                snap.get("cross_side") or "none",
                "na" if snap.get("cross_age") is None else str(snap.get("cross_age")),
                self.phase or "flat",
                "sl" if snap.get("sl_cooldown") else ("streak" if snap.get("loss_streak_blocked") else "off"),
                int(snap.get("trades_today") or 0),
                self.consecutive_losses,
                self.day_realized,
            )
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
