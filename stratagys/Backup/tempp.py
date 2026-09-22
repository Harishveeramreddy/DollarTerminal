```python
class Strategy:
    """NIFTY monthly futures + current-week (Tuesday) highest-OI option.

    STRATEGY: 15-Minute Opening Range Breakout (ORB) + EMA9 confirmation

    Opening Range:
      * 09:15-09:30 IST
      * Opening Range High = highest price during first 15 minutes
      * Opening Range Low  = lowest price during first 15 minutes

    ENTRY:
      CE:
        * 15-minute opening range must be established
        * 5-minute candle closes ABOVE Opening Range High
        * 5-minute candle closes ABOVE EMA9
        * EMA9 is rising
        * breakout candle is bullish
        * breakout candle has a meaningful body
        * breakout candle closes strongly near its high
        -> Buy highest-OI ITM/current-week CE

      PE:
        * 15-minute opening range must be established
        * 5-minute candle closes BELOW Opening Range Low
        * 5-minute candle closes BELOW EMA9
        * EMA9 is falling
        * breakout candle is bearish
        * breakout candle has a meaningful body
        * breakout candle closes strongly near its low
        -> Buy highest-OI ITM/current-week PE

    EXIT:
      UNCHANGED FROM ORIGINAL STRATEGY

      CE:
        * bearish candle
        * EMA5 crossed from above this candle's 50% to below it
        * exit after candle closes

      PE:
        * bullish candle
        * EMA5 crossed from below this candle's 50% to above it
        * exit after candle closes

    STOP-LOSS:
      * Option premium down 10% or more from entry
      * checked every tick

    SESSION:
      * ORB formation: 09:15-09:30
      * entries: 09:30-14:30
      * signal exits: continue until 15:00
      * square-off: 15:00

    SIZE:
      * 80% of available cash
      * whole lots only
    """

    INTERVAL = "5m"

    EMA_FAST = 5
    EMA_SLOW = 9

    CAPITAL_FRACTION = 0.8

    FUT_EXPIRY = "current_month"
    EXPIRY = "current_week"

    # ---------------------------------------------------------
    # SESSION
    # ---------------------------------------------------------

    MARKET_OPEN_HHMM = 915
    ORB_END_HHMM = 930

    ENTRY_START_HHMM = 930
    ENTRY_CUTOFF_HHMM = 1430

    SQUARE_OFF_HHMM = 1500

    STOP_LOSS_PCT = -10.0

    # ---------------------------------------------------------
    # ENTRY FILTERS
    # ---------------------------------------------------------

    # Minimum candle body as percentage of candle range.
    MIN_BODY_RATIO = 0.35

    # CE candle must close in upper 60% of range.
    # PE candle must close in lower 40% of range.
    CLOSE_LOCATION = 0.60

    # Minimum close distance from EMA9.
    MIN_EMA_DISTANCE_PCT = 0.05

    def __init__(self):
        self.fut = None

        self.side = None
        self.opt = None
        self.entry_px = None

        # ORB state
        self.orb_high = None
        self.orb_low = None
        self.orb_ready = False

        # Prevent multiple entries from the same breakout.
        self.orb_ce_triggered = False
        self.orb_pe_triggered = False

        # Track trading date so ORB resets every day.
        self.trading_date = None

    # =========================================================
    # START
    # =========================================================

    def on_start(self, ctx):

        self.fut = ctx.futures(self.FUT_EXPIRY)

        if not self.fut:
            ctx.log(
                "no monthly futures for " + ctx.underlying
            )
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
            % (
                self.fut["symbol"],
                len(bars)
            )
        )

        ctx.log(
            "ORB: 09:15-09:30 IST"
        )

        ctx.log(
            "options: current week Tuesday expiry"
        )

        ctx.log(
            "available cash Rs %.2f - using %.0f%%"
            % (
                ctx.available_cash(),
                self.CAPITAL_FRACTION * 100
            )
        )

        ctx.log(
            "entries: 09:30-14:30 | square-off: 15:00 | "
            "SL: %.0f%%"
            % self.STOP_LOSS_PCT
        )

    # =========================================================
    # RESET DAILY STATE
    # =========================================================

    def _reset_daily_state(self, ctx, now):

        current_date = now.get("date")

        if current_date is None:
            return

        if self.trading_date != current_date:

            self.trading_date = current_date

            self.orb_high = None
            self.orb_low = None

            self.orb_ready = False

            self.orb_ce_triggered = False
            self.orb_pe_triggered = False

            ctx.log(
                "NEW TRADING DAY %s - ORB state reset"
                % current_date
            )

    # =========================================================
    # UPDATE ORB
    # =========================================================

    def _update_orb(self, ctx, bars):

        if not bars:
            return

        orb_high = None
        orb_low = None

        for bar in bars:

            # Expecting candle timestamps from ctx.candles /
            # ctx.closed_bars.
            hhmm = self._bar_hhmm(bar)

            if hhmm is None:
                continue

            # Only candles inside 09:15-09:30.
            if hhmm < self.MARKET_OPEN_HHMM:
                continue

            if hhmm >= self.ORB_END_HHMM:
                continue

            high = bar.get("high")
            low = bar.get("low")

            if high is None or low is None:
                continue

            try:
                high = float(high)
                low = float(low)
            except (TypeError, ValueError):
                continue

            if orb_high is None or high > orb_high:
                orb_high = high

            if orb_low is None or low < orb_low:
                orb_low = low

        if orb_high is None or orb_low is None:
            return

        self.orb_high = orb_high
        self.orb_low = orb_low

    # =========================================================
    # GET BAR TIME
    # =========================================================

    def _bar_hhmm(self, bar):

        value = (
            bar.get("hhmm")
            or bar.get("time")
            or bar.get("timestamp")
        )

        if value is None:
            return None

        # If API already provides HHMM.
        if isinstance(value, int):
            if 0 <= value <= 2359:
                return value

        # String such as "09:15".
        if isinstance(value, str):

            try:
                text = value[-5:]

                if ":" in text:
                    hour, minute = text.split(":")[:2]

                    return (
                        int(hour) * 100
                        + int(minute)
                    )

            except (TypeError, ValueError):
                pass

        return None

    # =========================================================
    # MAIN TICK
    # =========================================================

    def on_tick(self, ctx, tick):

        now = ctx.now_ist()

        self._reset_daily_state(ctx, now)

        # -----------------------------------------------------
        # SQUARE OFF - UNCHANGED
        # -----------------------------------------------------

        if now["hhmm"] >= self.SQUARE_OFF_HHMM:

            if ctx.position():

                ctx.log(
                    "SQUARE OFF at %s IST - flatten orders "
                    "and positions"
                    % now["time"]
                )

                ctx.flatten()

                self.side = None
                self.opt = None
                self.entry_px = None

            return

        if not self.fut:
            return

        # -----------------------------------------------------
        # STOP LOSS - UNCHANGED
        # -----------------------------------------------------

        if ctx.position() and self._exit_stop_loss(ctx, tick):
            return

        # -----------------------------------------------------
        # ONLY PROCESS FUTURES TICKS
        # -----------------------------------------------------

        if tick.get("symbol") != self.fut["symbol"]:
            return

        # -----------------------------------------------------
        # CLOSE 5-MINUTE BAR
        # -----------------------------------------------------

        closed = ctx.on_bar(
            tick,
            self.INTERVAL
        )

        if not closed:
            return

        bars = ctx.closed_bars(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL,
        )

        if len(bars) < self.EMA_SLOW + 2:
            return

        # -----------------------------------------------------
        # BUILD ORB
        # -----------------------------------------------------

        self._update_orb(ctx, bars)

        # ORB becomes valid after 09:30.
        if now["hhmm"] >= self.ORB_END_HHMM:

            if (
                self.orb_high is not None
                and self.orb_low is not None
            ):

                if not self.orb_ready:

                    self.orb_ready = True

                    ctx.log(
                        "ORB READY | HIGH=%.2f | LOW=%.2f | "
                        "RANGE=%.2f"
                        % (
                            self.orb_high,
                            self.orb_low,
                            self.orb_high - self.orb_low,
                        )
                    )

        # -----------------------------------------------------
        # EMA
        # -----------------------------------------------------

        closes = [
            b["close"]
            for b in bars
        ]

        ema5 = ctx.ema(
            closes,
            self.EMA_FAST
        )

        ema9 = ctx.ema(
            closes,
            self.EMA_SLOW
        )

        if len(ema5) < 2 or len(ema9) < 2:
            return

        if (
            ema5[-1] is None
            or ema5[-2] is None
            or ema9[-1] is None
            or ema9[-2] is None
        ):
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

        # -----------------------------------------------------
        # CANDLE METRICS
        # -----------------------------------------------------

        candle_range = h - l

        if candle_range <= 0:
            return

        candle_body = abs(c - o)

        body_ratio = (
            candle_body
            / candle_range
        )

        close_location = (
            c - l
        ) / candle_range

        candle_mid = (
            h + l
        ) / 2.0

        ctx.log(
            "close=%.2f EMA5=%.2f EMA9=%.2f "
            "ORB_H=%.2f ORB_L=%.2f "
            "open=%.2f high=%.2f low=%.2f "
            "body=%.1f%% closeLoc=%.1f%%"
            % (
                c,
                e5,
                e9,
                self.orb_high or 0,
                self.orb_low or 0,
                o,
                h,
                l,
                body_ratio * 100,
                close_location * 100,
            )
        )

        # =====================================================
        # EXIT LOGIC - COMPLETELY UNCHANGED
        # =====================================================

        if ctx.position():

            if self.side == "CE":

                bearish_candle = c < o

                ema5_crossed_below_50 = (
                    e51 >= candle_mid
                    and e5 < candle_mid
                )

                if (
                    bearish_candle
                    and ema5_crossed_below_50
                ):

                    ctx.log(
                        "EXIT CE: bearish candle + EMA5 crossed "
                        "below this candle 50%% (%.2f)"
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

                if (
                    bullish_candle
                    and ema5_crossed_above_50
                ):

                    ctx.log(
                        "EXIT PE: bullish candle + EMA5 crossed "
                        "above this candle 50%% (%.2f)"
                        % candle_mid
                    )

                    ctx.flatten()

                    self.side = None
                    self.opt = None
                    self.entry_px = None

                return

        # =====================================================
        # ENTRY TIME
        # =====================================================

        hhmm = now["hhmm"]

        if (
            hhmm < self.ENTRY_START_HHMM
            or hhmm > self.ENTRY_CUTOFF_HHMM
        ):
            return

        # -----------------------------------------------------
        # ORB MUST BE READY
        # -----------------------------------------------------

        if not self.orb_ready:
            return

        if (
            self.orb_high is None
            or self.orb_low is None
        ):
            return

        # =====================================================
        # EMA DIRECTION
        # =====================================================

        ema9_rising = e9 > e91
        ema9_falling = e9 < e91

        # =====================================================
        # EMA DISTANCE
        # =====================================================

        if e9 != 0:

            ema_distance_pct = (
                abs(c - e9)
                / abs(e9)
            ) * 100.0

        else:

            ema_distance_pct = 0.0

        enough_ema_distance = (
            ema_distance_pct
            >= self.MIN_EMA_DISTANCE_PCT
        )

        # =====================================================
        # CANDLE STRENGTH
        # =====================================================

        strong_body = (
            body_ratio
            >= self.MIN_BODY_RATIO
        )

        bullish_candle = c > o
        bearish_candle = c < o

        # =====================================================
        # CE ORB BREAKOUT
        # =====================================================

        crossed_orb_high = (
            c > self.orb_high
            and c1 <= self.orb_high
        )

        strong_bullish_close = (
            close_location
            >= self.CLOSE_LOCATION
        )

        valid_ce_entry = (
            crossed_orb_high
            and c > e9
            and ema9_rising
            and bullish_candle
            and strong_body
            and strong_bullish_close
            and enough_ema_distance
            and not self.orb_ce_triggered
        )

        # =====================================================
        # PE ORB BREAKOUT
        # =====================================================

        crossed_orb_low = (
            c < self.orb_low
            and c1 >= self.orb_low
        )

        strong_bearish_close = (
            close_location
            <= (1.0 - self.CLOSE_LOCATION)
        )

        valid_pe_entry = (
            crossed_orb_low
            and c < e9
            and ema9_falling
            and bearish_candle
            and strong_body
            and strong_bearish_close
            and enough_ema_distance
            and not self.orb_pe_triggered
        )

        # =====================================================
        # LOG SIGNAL CONDITIONS
        # =====================================================

        if crossed_orb_high:

            ctx.log(
                "CE ORB BREAKOUT CHECK | "
                "ORB_HIGH=%.2f close=%.2f EMA9=%.2f "
                "EMA9_rising=%s body=%.1f%% "
                "closeLoc=%.1f%% distance=%.3f%%"
                % (
                    self.orb_high,
                    c,
                    e9,
                    ema9_rising,
                    body_ratio * 100,
                    close_location * 100,
                    ema_distance_pct,
                )
            )

        if crossed_orb_low:

            ctx.log(
                "PE ORB BREAKOUT CHECK | "
                "ORB_LOW=%.2f close=%.2f EMA9=%.2f "
                "EMA9_falling=%s body=%.1f%% "
                "closeLoc=%.1f%% distance=%.3f%%"
                % (
                    self.orb_low,
                    c,
                    e9,
                    ema9_falling,
                    body_ratio * 100,
                    close_location * 100,
                    ema_distance_pct,
                )
            )

        # =====================================================
        # CE ENTRY
        # =====================================================

        if valid_ce_entry:

            ctx.log(
                "VALID CE ENTRY | 15m ORB HIGH BREAKOUT + "
                "EMA9 ABOVE + EMA9 RISING + "
                "STRONG BULLISH CANDLE"
            )

            self.orb_ce_triggered = True

            self._enter(
                ctx,
                "CE"
            )

            return

        # =====================================================
        # PE ENTRY
        # =====================================================

        if valid_pe_entry:

            ctx.log(
                "VALID PE ENTRY | 15m ORB LOW BREAKOUT + "
                "EMA9 BELOW + EMA9 FALLING + "
                "STRONG BEARISH CANDLE"
            )

            self.orb_pe_triggered = True

            self._enter(
                ctx,
                "PE"
            )

            return

    # =========================================================
    # OPTION ENTRY
    # =========================================================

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

            ctx.log(
                "no OI strike for " + option_type
            )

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
                "skip %s: 80%% budget Rs %.2f cannot buy "
                "1 lot at Rs %.2f "
                "(premium %.2f x lot %s)"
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
            "ENTRY %s %s | symbol=%s | expiry=%s | "
            "strike=%s | spot=%s | ATM=%s | OI=%s | "
            "lots=%s | qty=%s | cash=%.2f | budget=%.2f"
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

    # =========================================================
    # OPTION LTP
    # =========================================================

    def _option_ltp(self, ctx, tick):

        opt = self.opt

        if not opt:
            return None

        if tick.get("symbol") == opt["symbol"]:

            try:

                px = float(
                    tick.get("ltp")
                )

                if px > 0:
                    return px

            except (TypeError, ValueError):
                pass

        return ctx.ltp(
            opt["symbol"],
            opt["exchange"]
        )

    # =========================================================
    # STOP LOSS - UNCHANGED
    # =========================================================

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

        ltp = self._option_ltp(
            ctx,
            tick
        )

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

    # =========================================================
    # STOP - UNCHANGED
    # =========================================================

    def on_stop(self, ctx):

        ctx.log(
            "Strategy stopped - flattening position"
        )

        ctx.flatten()

        self.side = None
        self.opt = None
        self.entry_px = None