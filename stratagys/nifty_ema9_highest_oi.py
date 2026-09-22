class Strategy:
    """NIFTY monthly futures + current-week (Tuesday) highest-OI option.

    Indicators: ctx.ema / ctx.rsi / ctx.talib.* are TA-Lib (do not import talib).
    Whatever you call is also drawn on the live chart.

    Signals come from the monthly futures. Option strikes are taken from
    the current week's chain — NIFTY weekly expiry is every Tuesday.

    ENTRY:
      * 5-minute candle close crosses EMA 9
      * EMA 9 must slope in the same direction
      * Breakout candle must have meaningful body
      * Breakout candle must close strongly in the breakout direction
      * Close must have sufficient distance from EMA 9
      * Avoid weak / indecisive EMA crosses

    EXIT:
      UNCHANGED
    """

    INTERVAL = "5m"
    EMA_FAST = 5
    EMA_SLOW = 9

    CAPITAL_FRACTION = 0.8

    FUT_EXPIRY = "current_month"
    EXPIRY = "current_week"

    ENTRY_START_HHMM = 930
    ENTRY_CUTOFF_HHMM = 1430
    SQUARE_OFF_HHMM = 1500

    STOP_LOSS_PCT = -10.0

    # ---------------------------------------------------------
    # ENTRY FILTERS
    # ---------------------------------------------------------

    # Minimum candle body as % of candle range.
    # Example: 0.35 = body must be at least 35% of range.
    MIN_BODY_RATIO = 0.35

    # Candle close location.
    # CE: close must be in upper 60% of candle.
    # PE: close must be in lower 60% of candle.
    CLOSE_LOCATION = 0.60

    # Minimum distance between close and EMA9 as % of EMA9.
    # Prevents tiny EMA crosses.
    MIN_EMA_DISTANCE_PCT = 0.05

    # EMA9 slope must be at least this much.
    # 0.0 means simply rising/falling.
    MIN_EMA_SLOPE_PCT = 0.0

    def __init__(self):
        self.fut = None
        self.side = None
        self.opt = None
        self.entry_px = None

    def on_start(self, ctx):
        self.fut = ctx.futures(self.FUT_EXPIRY)

        if not self.fut:
            ctx.log("no monthly futures for " + ctx.underlying)
            return

        ctx.subscribe(
            self.fut["symbol"],
            self.fut["exchange"]
        )

        bars = ctx.candles(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL,
            days=5,
        )

        ctx.log(
            "watching %s (%d history bars)"
            % (self.fut["symbol"], len(bars))
        )

        ctx.log(
            "options: current week Tuesday expiry (rank=%s)"
            % self.EXPIRY
        )

        ctx.log(
            "available cash Rs %.2f (will use %.0f%%)"
            % (
                ctx.available_cash(),
                self.CAPITAL_FRACTION * 100
            )
        )

        ctx.log(
            "session IST: entries 09:30-14:30, square-off 15:00, "
            "stop-loss %.0f%%"
            % self.STOP_LOSS_PCT
        )

        ctx.log(
            "entry filters: body>=%.0f%% range, "
            "close location>=%.0f%%, EMA distance>=%.2f%%"
            % (
                self.MIN_BODY_RATIO * 100,
                self.CLOSE_LOCATION * 100,
                self.MIN_EMA_DISTANCE_PCT
            )
        )

    def on_tick(self, ctx, tick):
        now = ctx.now_ist()

        # ---------------------------------------------------------
        # EXIT / SQUARE OFF - UNCHANGED
        # ---------------------------------------------------------

        if now["hhmm"] >= self.SQUARE_OFF_HHMM:
            if ctx.position():
                ctx.log(
                    "SQUARE OFF at %s IST - flatten orders and positions"
                    % now["time"]
                )
                ctx.flatten()
                self.side = None
                self.opt = None
                self.entry_px = None
            return

        if not self.fut:
            return

        if ctx.position() and self._exit_stop_loss(ctx, tick):
            return

        if tick.get("symbol") != self.fut["symbol"]:
            return

        closed = ctx.on_bar(tick, self.INTERVAL)

        if not closed:
            return

        bars = ctx.closed_bars(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL,
        )

        if len(bars) < self.EMA_SLOW + 2:
            return

        closes = [b["close"] for b in bars]

        ema5 = ctx.ema(closes, self.EMA_FAST)  # TA-Lib
        ema9 = ctx.ema(closes, self.EMA_SLOW)

        if len(ema5) < 2 or len(ema9) < 2:
            return

        if ema5[-1] is None or ema5[-2] is None:
            return

        if ema9[-1] is None or ema9[-2] is None:
            return

        candle = bars[-1]
        previous_candle = bars[-2]

        c = candle["close"]
        o = candle["open"]
        h = candle["high"]
        l = candle["low"]

        c1 = previous_candle["close"]

        e5 = ema5[-1]
        e51 = ema5[-2]

        e9 = ema9[-1]
        e91 = ema9[-2]

        # ---------------------------------------------------------
        # CANDLE INFORMATION
        # ---------------------------------------------------------

        candle_range = h - l

        if candle_range <= 0:
            return

        candle_body = abs(c - o)

        body_ratio = candle_body / candle_range

        close_location = (c - l) / candle_range

        # ---------------------------------------------------------
        # LOG
        # ---------------------------------------------------------

        candle_mid = (h + l) / 2.0

        ctx.log(
            "close=%.2f EMA5=%.2f EMA9=%.2f "
            "open=%.2f high=%.2f low=%.2f 50%%=%.2f "
            "body=%.1f%% closeLoc=%.1f%%"
            % (
                c,
                e5,
                e9,
                o,
                h,
                l,
                candle_mid,
                body_ratio * 100,
                close_location * 100,
            )
        )

        # =========================================================
        # EXIT LOGIC - COMPLETELY UNCHANGED
        # =========================================================

        if ctx.position():

            if self.side == "CE":

                bearish_candle = c < o

                ema5_crossed_below_50 = (
                    e51 >= candle_mid
                    and e5 < candle_mid
                )

                if bearish_candle and ema5_crossed_below_50:

                    ctx.log(
                        "EXIT CE: bearish candle + EMA5 crossed below "
                        "this candle 50%% (%.2f)"
                        % candle_mid
                    )

                    ctx.flatten()

                    self.side = None
                    self.opt = None
                    self.entry_px = None

                return

            if self.side == "PE":

                bullish_candle = c > o

                ema5_crossed_above_50 = (
                    e51 <= candle_mid
                    and e5 > candle_mid
                )

                if bullish_candle and ema5_crossed_above_50:

                    ctx.log(
                        "EXIT PE: bullish candle + EMA5 crossed above "
                        "this candle 50%% (%.2f)"
                        % candle_mid
                    )

                    ctx.flatten()

                    self.side = None
                    self.opt = None
                    self.entry_px = None

                return

        # =========================================================
        # ENTRY TIME FILTER - UNCHANGED
        # =========================================================

        hhmm = now["hhmm"]

        if (
            hhmm < self.ENTRY_START_HHMM
            or hhmm > self.ENTRY_CUTOFF_HHMM
        ):
            return

        # =========================================================
        # BASIC EMA CROSS
        # =========================================================

        crossed_above = (
            c1 <= e91
            and c > e9
        )

        crossed_below = (
            c1 >= e91
            and c < e9
        )

        # =========================================================
        # EMA9 SLOPE
        # =========================================================

        ema9_rising = e9 > e91
        ema9_falling = e9 < e91

        if e91 != 0:
            ema9_slope_pct = (
                (e9 - e91) / e91
            ) * 100.0
        else:
            ema9_slope_pct = 0.0

        # =========================================================
        # DISTANCE FROM EMA9
        # =========================================================

        if e9 != 0:
            ema_distance_pct = (
                abs(c - e9) / e9
            ) * 100.0
        else:
            ema_distance_pct = 0.0

        enough_ema_distance = (
            ema_distance_pct >= self.MIN_EMA_DISTANCE_PCT
        )

        # =========================================================
        # CANDLE BODY FILTER
        # =========================================================

        strong_body = (
            body_ratio >= self.MIN_BODY_RATIO
        )

        # =========================================================
        # CE ENTRY
        # =========================================================

        if crossed_above:

            bullish_candle = c > o

            strong_bullish_close = (
                close_location >= self.CLOSE_LOCATION
            )

            valid_ce_entry = (
                crossed_above
                and ema9_rising
                and bullish_candle
                and strong_body
                and strong_bullish_close
                and enough_ema_distance
                and ema9_slope_pct >= self.MIN_EMA_SLOPE_PCT
            )

            ctx.log(
                "CE SIGNAL CHECK | cross=%s slope=%s "
                "bullish=%s body=%s close_strength=%s "
                "distance=%s"
                % (
                    crossed_above,
                    ema9_rising,
                    bullish_candle,
                    strong_body,
                    strong_bullish_close,
                    enough_ema_distance,
                )
            )

            if valid_ce_entry:

                ctx.log(
                    "VALID CE ENTRY: EMA9 bullish crossover "
                    "+ rising EMA9 + strong bullish candle"
                )

                self._enter(ctx, "CE")

            else:

                ctx.log(
                    "SKIP CE: weak EMA9 crossover / "
                    "insufficient confirmation"
                )

            return

        # =========================================================
        # PE ENTRY
        # =========================================================

        if crossed_below:

            bearish_candle = c < o

            strong_bearish_close = (
                close_location <= (1.0 - self.CLOSE_LOCATION)
            )

            valid_pe_entry = (
                crossed_below
                and ema9_falling
                and bearish_candle
                and strong_body
                and strong_bearish_close
                and enough_ema_distance
                and ema9_slope_pct <= -self.MIN_EMA_SLOPE_PCT
            )

            ctx.log(
                "PE SIGNAL CHECK | cross=%s slope=%s "
                "bearish=%s body=%s close_strength=%s "
                "distance=%s"
                % (
                    crossed_below,
                    ema9_falling,
                    bearish_candle,
                    strong_body,
                    strong_bearish_close,
                    enough_ema_distance,
                )
            )

            if valid_pe_entry:

                ctx.log(
                    "VALID PE ENTRY: EMA9 bearish crossover "
                    "+ falling EMA9 + strong bearish candle"
                )

                self._enter(ctx, "PE")

            else:

                ctx.log(
                    "SKIP PE: weak EMA9 crossover / "
                    "insufficient confirmation"
                )

    # =============================================================
    # OPTION ENTRY - UNCHANGED
    # =============================================================

    def _enter(self, ctx, option_type):

        hhmm = ctx.now_ist()["hhmm"]

        if (
            hhmm < self.ENTRY_START_HHMM
            or hhmm > self.ENTRY_CUTOFF_HHMM
        ):
            return

        pick = ctx.highest_oi(
            option_type,
            expiry=self.EXPIRY
        )

        if not pick:
            ctx.log("no OI strike for " + option_type)
            return

        premium = (
            pick.get("ltp")
            or ctx.ltp(
                pick["symbol"],
                pick["exchange"]
            )
            or 0
        )

        sized = ctx.size_lots(
            premium,
            pick["lotsize"] or 1,
            self.CAPITAL_FRACTION
        )

        if sized["lots"] < 1:

            ctx.log(
                "skip %s: 80%% budget Rs %.2f cannot buy 1 lot "
                "at Rs %.2f (premium %.2f x lot %s)"
                % (
                    option_type,
                    sized["budget"],
                    sized["cost_per_lot"],
                    premium,
                    sized["lotsize"],
                )
            )

            return

        ctx.buy(
            pick["symbol"],
            pick["exchange"],
            sized["qty"]
        )

        ctx.subscribe(
            pick["symbol"],
            pick["exchange"]
        )

        self.side = option_type
        self.opt = pick
        self.entry_px = premium

        ctx.log(
            "ENTRY %s %s | symbol=%s | expiry=%s | strike=%s | "
            "spot=%s | ATM=%s | OI=%s | lots=%s | qty=%s | "
            "cash=%.2f | budget=%.2f"
            % (
                option_type,
                pick.get("moneyness") or "ITM",
                pick["symbol"],
                pick.get("expiry"),
                pick.get("strike"),
                pick.get("spot"),
                pick.get("atm_strike"),
                pick["oi"],
                sized["lots"],
                sized["qty"],
                sized["available"],
                sized["budget"],
            )
        )

    # =============================================================
    # OPTION LTP - UNCHANGED
    # =============================================================

    def _option_ltp(self, ctx, tick):

        opt = self.opt

        if not opt:
            return None

        if tick.get("symbol") == opt["symbol"]:

            try:
                px = float(tick.get("ltp"))

                if px > 0:
                    return px

            except (TypeError, ValueError):
                pass

        return ctx.ltp(
            opt["symbol"],
            opt["exchange"]
        )

    # =============================================================
    # STOP LOSS - UNCHANGED
    # =============================================================

    def _exit_stop_loss(self, ctx, tick):

        opt = self.opt

        if not opt:
            return False

        entry = (
            ctx.avg_price(
                opt["symbol"],
                opt["exchange"]
            )
            or self.entry_px
        )

        if not entry or entry <= 0:
            return False

        ltp = self._option_ltp(ctx, tick)

        if not ltp or ltp <= 0:
            return False

        pnl_pct = (
            (float(ltp) - float(entry))
            / float(entry)
            * 100.0
        )

        if pnl_pct > self.STOP_LOSS_PCT:
            return False

        ctx.log(
            "EXIT %s: stop-loss %.2f%% "
            "(limit %.0f%%) entry=%.2f ltp=%.2f"
            % (
                self.side or "OPT",
                pnl_pct,
                self.STOP_LOSS_PCT,
                entry,
                ltp,
            )
        )

        ctx.flatten()

        self.side = None
        self.opt = None
        self.entry_px = None

        return True

    # =============================================================
    # STOP - UNCHANGED
    # =============================================================

    def on_stop(self, ctx):

        ctx.log(
            "Strategy stopped - flattening position"
        )

        ctx.flatten()

        self.side = None
        self.opt = None
        self.entry_px = None