class Strategy:
    """
    NIFTY EMA MOMENTUM STRATEGY
    ============================

    SIGNAL:
        NIFTY monthly futures

    TIMEFRAME:
        5-minute

    INDICATORS:
        EMA 5
        EMA 9
        EMA 21
        VWAP


    CE ENTRY
    --------

        1. EMA5 > EMA9 > EMA21
        2. EMA9 rising
        3. Close > EMA21
        4. Close > VWAP
        5. Bullish candle
        6. Candle body >= 40% of range
        7. Price not > 0.30% away from EMA9


    PE ENTRY
    --------

        1. EMA5 < EMA9 < EMA21
        2. EMA9 falling
        3. Close < EMA21
        4. Close < VWAP
        5. Bearish candle
        6. Candle body >= 40% of range
        7. Price not > 0.30% away from EMA9


    OPTION SELECTION
    ----------------

        CE signal:
            Buy nearest 1-step ITM CE

        PE signal:
            Buy nearest 1-step ITM PE


    EXITS
    -----

        +8 option points:
            Enable breakeven protection

        +10 option points:
            Book 50% if position has multiple lots

        Remaining position:
            CE -> exit when EMA5 < EMA9
            PE -> exit when EMA5 > EMA9

        Initial stop:
            Based on underlying signal candle


    SESSION
    -------

        Morning:
            09:30 - 11:30

        Afternoon:
            13:30 - 14:45

        Hard exit:
            15:00


    POSITION SIZE
    -------------

        80% available capital

    MAX TRADES
    ----------

        3 per day
    """

    # ==========================================================
    # CONFIGURATION
    # ==========================================================

    INTERVAL = "5m"

    EMA_FAST = 5
    EMA_CONFIRM = 9
    EMA_TREND = 21

    CAPITAL_FRACTION = 0.80

    # Profit management
    PROTECT_AT = 8.0
    TARGET_POINTS = 10.0

    # Candle filter
    BODY_MIN_RATIO = 0.40

    # Maximum distance from EMA9
    MAX_EXTENSION_PCT = 0.30

    # Underlying stop buffer
    STOP_BUFFER_POINTS = 5.0

    # Futures
    FUT_EXPIRY = "current_month"

    # Options
    OPTION_EXPIRY = "current_week"

    # 1 = nearest ITM
    ITM_STEPS = 1

    # Session
    HARD_EXIT_HHMM = 1500

    # Maximum trades
    MAX_TRADES_PER_DAY = 3

    # ==========================================================
    # STATE
    # ==========================================================

    def __init__(self):

        self.fut = None

        self.side = None
        self.opt = None

        self.entry_price = None
        self.entry_underlying = None

        self.initial_stop = None

        self.partial_booked = False
        self.stop_to_breakeven = False

        self.trades_today = 0
        self.current_date = None

    # ==========================================================
    # START
    # ==========================================================

    def on_start(self, ctx):

        self.fut = ctx.futures(
            self.FUT_EXPIRY
        )

        if not self.fut:

            ctx.log(
                "No monthly futures available"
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
            days=5
        )

        ctx.log(
            "Watching %s | history bars=%d"
            % (
                self.fut["symbol"],
                len(bars)
            )
        )

        ctx.log(
            "NIFTY EMA Momentum Strategy started"
        )

        ctx.log(
            "Option selection: nearest 1-step ITM"
        )

    # ==========================================================
    # MAIN TICK
    # ==========================================================

    def on_tick(self, ctx, tick):

        if not self.fut:
            return

        if tick.get("symbol") != self.fut["symbol"]:
            return

        now = ctx.now_ist()

        self._reset_daily_counter(now)

        # ------------------------------------------------------
        # HARD EXIT
        # ------------------------------------------------------

        if now["hhmm"] >= self.HARD_EXIT_HHMM:

            if ctx.position():

                ctx.log(
                    "HARD EXIT at %s IST"
                    % now["time"]
                )

                ctx.flatten()

            self._reset_position_state()

            return

        # ------------------------------------------------------
        # Build 5-minute candle
        # ------------------------------------------------------

        closed = ctx.on_bar(
            tick,
            self.INTERVAL
        )

        if not closed:
            return

        # ------------------------------------------------------
        # Manage open position
        #
        # Position management is allowed throughout the day.
        # ------------------------------------------------------

        if ctx.position():

            self._manage_position(ctx)

            return

        # ------------------------------------------------------
        # Entry session
        # ------------------------------------------------------

        if not self._is_entry_session(
            now["hhmm"]
        ):

            return

        # ------------------------------------------------------
        # Maximum daily trades
        # ------------------------------------------------------

        if (
            self.trades_today >=
            self.MAX_TRADES_PER_DAY
        ):

            ctx.log(
                "Maximum daily trades reached: %d"
                % self.MAX_TRADES_PER_DAY
            )

            return

        # ------------------------------------------------------
        # Closed futures candles
        # ------------------------------------------------------

        bars = ctx.closed_bars(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL
        )

        if len(bars) < 30:
            return

        closes = [
            b["close"]
            for b in bars
        ]

        # ------------------------------------------------------
        # EMA 5
        # ------------------------------------------------------

        ema5 = ctx.ema(
            closes,
            self.EMA_FAST
        )

        # ------------------------------------------------------
        # EMA 9
        # ------------------------------------------------------

        ema9 = ctx.ema(
            closes,
            self.EMA_CONFIRM
        )

        # ------------------------------------------------------
        # EMA 21
        # ------------------------------------------------------

        ema21 = ctx.ema(
            closes,
            self.EMA_TREND
        )

        if (
            len(ema5) < 2 or
            len(ema9) < 2 or
            len(ema21) < 2
        ):
            return

        if (
            ema5[-1] is None or
            ema5[-2] is None or
            ema9[-1] is None or
            ema9[-2] is None or
            ema21[-1] is None or
            ema21[-2] is None
        ):
            return

        # ------------------------------------------------------
        # Current candle
        # ------------------------------------------------------

        candle = bars[-1]

        o = candle["open"]
        h = candle["high"]
        l = candle["low"]
        c = candle["close"]

        # ------------------------------------------------------
        # EMA values
        # ------------------------------------------------------

        e5 = ema5[-1]
        e5_prev = ema5[-2]

        e9 = ema9[-1]
        e9_prev = ema9[-2]

        e21 = ema21[-1]
        e21_prev = ema21[-2]

        # ------------------------------------------------------
        # VWAP
        # ------------------------------------------------------

        vwap = self._calculate_session_vwap(
            bars
        )

        if vwap is None:
            return

        # ======================================================
        # CANDLE QUALITY
        # ======================================================

        candle_range = h - l

        if candle_range <= 0:
            return

        body = abs(c - o)

        body_ratio = (
            body /
            candle_range
        )

        if body_ratio < self.BODY_MIN_RATIO:

            ctx.log(
                "SKIP: weak candle | body %.1f%%"
                % (
                    body_ratio * 100
                )
            )

            return

        # ======================================================
        # EMA ALIGNMENT
        # ======================================================

        bullish_alignment = (
            e5 > e9 and
            e9 > e21
        )

        bearish_alignment = (
            e5 < e9 and
            e9 < e21
        )

        # ======================================================
        # EMA9 SLOPE
        # ======================================================

        ema9_rising = (
            e9 > e9_prev
        )

        ema9_falling = (
            e9 < e9_prev
        )

        # ======================================================
        # PRICE VS EMA21
        # ======================================================

        above_ema21 = (
            c > e21
        )

        below_ema21 = (
            c < e21
        )

        # ======================================================
        # PRICE VS VWAP
        # ======================================================

        above_vwap = (
            c > vwap
        )

        below_vwap = (
            c < vwap
        )

        # ======================================================
        # CANDLE DIRECTION
        # ======================================================

        bullish_candle = (
            c > o
        )

        bearish_candle = (
            c < o
        )

        # ======================================================
        # EMA9 EXTENSION FILTER
        # ======================================================

        extension_pct = (
            abs(c - e9) /
            e9
        ) * 100.0

        not_extended = (
            extension_pct <=
            self.MAX_EXTENSION_PCT
        )

        if not not_extended:

            ctx.log(
                "SKIP: price %.2f%% away from EMA9"
                % extension_pct
            )

            return

        # ======================================================
        # LOG
        # ======================================================

        ctx.log(
            "NIFTY | Close=%.2f | EMA5=%.2f | "
            "EMA9=%.2f | EMA21=%.2f | VWAP=%.2f | "
            "Body=%.1f%% | Extension=%.2f%%"
            % (
                c,
                e5,
                e9,
                e21,
                vwap,
                body_ratio * 100,
                extension_pct
            )
        )

        # ======================================================
        # CE SIGNAL
        # ======================================================

        ce_signal = (
            bullish_alignment and
            ema9_rising and
            above_ema21 and
            above_vwap and
            bullish_candle and
            body_ratio >= self.BODY_MIN_RATIO and
            not_extended
        )

        # ======================================================
        # PE SIGNAL
        # ======================================================

        pe_signal = (
            bearish_alignment and
            ema9_falling and
            below_ema21 and
            below_vwap and
            bearish_candle and
            body_ratio >= self.BODY_MIN_RATIO and
            not_extended
        )

        # ======================================================
        # CE ENTRY
        # ======================================================

        if ce_signal:

            ctx.log(
                "CE SIGNAL | EMA5>EMA9>EMA21 | "
                "Price>VWAP | bullish candle"
            )

            self._enter(
                ctx,
                "CE",
                c,
                l
            )

            return

        # ======================================================
        # PE ENTRY
        # ======================================================

        if pe_signal:

            ctx.log(
                "PE SIGNAL | EMA5<EMA9<EMA21 | "
                "Price<VWAP | bearish candle"
            )

            self._enter(
                ctx,
                "PE",
                c,
                h
            )

            return

    # ==========================================================
    # ENTER POSITION
    # ==========================================================

    def _enter(
        self,
        ctx,
        option_type,
        underlying_price,
        candle_extreme
    ):

        # ------------------------------------------------------
        # Get nearest ITM option
        # ------------------------------------------------------

        pick = self._get_nearest_itm_option(
            ctx,
            option_type
        )

        if not pick:

            ctx.log(
                "Unable to find nearest ITM %s"
                % option_type
            )

            return

        # ------------------------------------------------------
        # Option premium
        # ------------------------------------------------------

        premium = (
            pick.get("ltp")
            or ctx.ltp(
                pick["symbol"],
                pick["exchange"]
            )
            or 0
        )

        if premium <= 0:

            ctx.log(
                "Invalid premium for %s"
                % pick["symbol"]
            )

            return

        # ------------------------------------------------------
        # Lot size
        # ------------------------------------------------------

        lotsize = (
            pick.get("lotsize")
            or 1
        )

        # ------------------------------------------------------
        # Position sizing
        # ------------------------------------------------------

        sized = ctx.size_lots(
            premium,
            lotsize,
            self.CAPITAL_FRACTION
        )

        if sized["lots"] < 1:

            ctx.log(
                "SKIP %s | premium=%.2f | "
                "lot=%s | budget=%.2f"
                % (
                    option_type,
                    premium,
                    lotsize,
                    sized["budget"]
                )
            )

            return

        # ------------------------------------------------------
        # BUY
        # ------------------------------------------------------

        ctx.buy(
            pick["symbol"],
            pick["exchange"],
            sized["qty"]
        )

        ctx.subscribe(
            pick["symbol"],
            pick["exchange"]
        )

        # ------------------------------------------------------
        # Save state
        # ------------------------------------------------------

        self.side = option_type
        self.opt = pick

        self.entry_price = premium
        self.entry_underlying = underlying_price

        # ------------------------------------------------------
        # Initial underlying stop
        # ------------------------------------------------------

        if option_type == "CE":

            self.initial_stop = (
                candle_extreme -
                self.STOP_BUFFER_POINTS
            )

        else:

            self.initial_stop = (
                candle_extreme +
                self.STOP_BUFFER_POINTS
            )

        self.partial_booked = False
        self.stop_to_breakeven = False

        self.trades_today += 1

        ctx.log(
            "ENTRY %s | ITM=%s | Strike=%s | "
            "Premium=%.2f | Qty=%s | Lots=%s | "
            "Underlying=%.2f | Stop=%.2f | "
            "Trade=%d"
            % (
                option_type,
                pick.get("moneyness", "ITM"),
                pick.get("strike"),
                premium,
                sized["qty"],
                sized["lots"],
                underlying_price,
                self.initial_stop,
                self.trades_today
            )
        )

    # ==========================================================
    # NEAREST ITM OPTION
    # ==========================================================

    def _get_nearest_itm_option(
        self,
        ctx,
        option_type
    ):
        """
        Select exactly ONE strike ITM.

        CE:
            ATM strike - 1 strike step

        PE:
            ATM strike + 1 strike step

        Example with 50-point strikes:

            NIFTY = 25,000

            CE -> 24,950 CE

            PE -> 25,050 PE

        The function first tries ctx.itm_option().
        If your framework does not provide it, it tries
        ctx.option_chain().
        """

        # ------------------------------------------------------
        # Preferred framework API
        # ------------------------------------------------------

        if hasattr(ctx, "itm_option"):

            pick = ctx.itm_option(
                option_type,
                expiry=self.OPTION_EXPIRY,
                steps=self.ITM_STEPS
            )

            if pick:
                return pick

        # ------------------------------------------------------
        # Fallback option-chain implementation
        # ------------------------------------------------------

        if hasattr(ctx, "option_chain"):

            chain = ctx.option_chain(
                expiry=self.OPTION_EXPIRY
            )

            if not chain:
                return None

            # Current NIFTY futures price
            spot = (
                ctx.ltp(
                    self.fut["symbol"],
                    self.fut["exchange"]
                )
                or 0
            )

            if spot <= 0:
                return None

            # Collect strikes
            strikes = sorted(
                set(
                    item.get("strike")
                    for item in chain
                    if item.get("strike") is not None
                )
            )

            if not strikes:
                return None

            # --------------------------------------------------
            # Find ATM
            # --------------------------------------------------

            atm = min(
                strikes,
                key=lambda x: abs(x - spot)
            )

            # --------------------------------------------------
            # CE ITM = one strike BELOW ATM
            # --------------------------------------------------

            if option_type == "CE":

                itm_strikes = [
                    s for s in strikes
                    if s < atm
                ]

                if len(itm_strikes) < self.ITM_STEPS:
                    return None

                strike = itm_strikes[
                    -self.ITM_STEPS
                ]

            # --------------------------------------------------
            # PE ITM = one strike ABOVE ATM
            # --------------------------------------------------

            else:

                itm_strikes = [
                    s for s in strikes
                    if s > atm
                ]

                if len(itm_strikes) < self.ITM_STEPS:
                    return None

                strike = itm_strikes[
                    self.ITM_STEPS - 1
                ]

            # --------------------------------------------------
            # Find actual contract
            # --------------------------------------------------

            for item in chain:

                if (
                    item.get("strike") == strike and
                    item.get("option_type") == option_type
                ):

                    return item

        return None

    # ==========================================================
    # POSITION MANAGEMENT
    # ==========================================================

    def _manage_position(
        self,
        ctx
    ):

        if not self.opt:
            return

        # ------------------------------------------------------
        # Current option price
        # ------------------------------------------------------

        option_price = (
            ctx.ltp(
                self.opt["symbol"],
                self.opt["exchange"]
            )
            or 0
        )

        if option_price <= 0:
            return

        # ------------------------------------------------------
        # Option P/L points
        # ------------------------------------------------------

        pnl_points = (
            option_price -
            self.entry_price
        )

        # ------------------------------------------------------
        # Current underlying price
        # ------------------------------------------------------

        underlying_price = (
            ctx.ltp(
                self.fut["symbol"],
                self.fut["exchange"]
            )
            or 0
        )

        # ======================================================
        # +8 POINT PROTECTION
        # ======================================================

        if (
            pnl_points >= self.PROTECT_AT and
            not self.stop_to_breakeven
        ):

            self.stop_to_breakeven = True

            ctx.log(
                "%s +%.2f points | "
                "BREAKEVEN protection enabled"
                % (
                    self.side,
                    pnl_points
                )
            )

        # ======================================================
        # +10 POINT TARGET
        # ======================================================

        if (
            pnl_points >= self.TARGET_POINTS and
            not self.partial_booked
        ):

            self._partial_exit(
                ctx
            )

            return

        # ======================================================
        # INITIAL UNDERLYING STOP
        # ======================================================

        if not self.stop_to_breakeven:

            if self.side == "CE":

                if (
                    underlying_price <=
                    self.initial_stop
                ):

                    ctx.log(
                        "CE STOP HIT | NIFTY %.2f <= %.2f"
                        % (
                            underlying_price,
                            self.initial_stop
                        )
                    )

                    ctx.flatten()

                    self._reset_position_state()

                    return

            else:

                if (
                    underlying_price >=
                    self.initial_stop
                ):

                    ctx.log(
                        "PE STOP HIT | NIFTY %.2f >= %.2f"
                        % (
                            underlying_price,
                            self.initial_stop
                        )
                    )

                    ctx.flatten()

                    self._reset_position_state()

                    return

        # ======================================================
        # BREAKEVEN EXIT
        # ======================================================

        if self.stop_to_breakeven:

            if option_price <= self.entry_price:

                ctx.log(
                    "%s BREAKEVEN EXIT | "
                    "entry=%.2f current=%.2f"
                    % (
                        self.side,
                        self.entry_price,
                        option_price
                    )
                )

                ctx.flatten()

                self._reset_position_state()

                return

        # ======================================================
        # EMA TRAILING EXIT
        # ======================================================

        bars = ctx.closed_bars(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL
        )

        if len(bars) < 30:
            return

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
            self.EMA_CONFIRM
        )

        if (
            len(ema5) < 2 or
            len(ema9) < 2
        ):
            return

        e5 = ema5[-1]
        e9 = ema9[-1]

        # ------------------------------------------------------
        # CE EXIT
        # ------------------------------------------------------

        if self.side == "CE":

            if e5 < e9:

                ctx.log(
                    "CE EXIT | EMA5 %.2f < EMA9 %.2f"
                    % (
                        e5,
                        e9
                    )
                )

                ctx.flatten()

                self._reset_position_state()

                return

        # ------------------------------------------------------
        # PE EXIT
        # ------------------------------------------------------

        elif self.side == "PE":

            if e5 > e9:

                ctx.log(
                    "PE EXIT | EMA5 %.2f > EMA9 %.2f"
                    % (
                        e5,
                        e9
                    )
                )

                ctx.flatten()

                self._reset_position_state()

                return

    # ==========================================================
    # PARTIAL PROFIT
    # ==========================================================

    def _partial_exit(
        self,
        ctx
    ):

        if not self.opt:
            return

        position = ctx.position()

        if not position:
            return

        qty = position.get(
            "qty",
            0
        )

        if qty <= 0:
            return

        lotsize = (
            self.opt.get("lotsize")
            or 1
        )

        # ------------------------------------------------------
        # One lot
        # ------------------------------------------------------

        if qty <= lotsize:

            ctx.log(
                "+10 target reached | "
                "one lot | keeping full position "
                "for EMA trail"
            )

            self.partial_booked = True

            return

        # ------------------------------------------------------
        # Sell 50%
        # ------------------------------------------------------

        half_qty = qty // 2

        partial_qty = (
            half_qty // lotsize
        ) * lotsize

        if partial_qty <= 0:

            self.partial_booked = True

            return

        ctx.sell(
            self.opt["symbol"],
            self.opt["exchange"],
            partial_qty
        )

        self.partial_booked = True

        ctx.log(
            "PARTIAL PROFIT | +%.2f points | "
            "sold=%s | remaining position trailing"
            % (
                self.TARGET_POINTS,
                partial_qty
            )
        )

    # ==========================================================
    # SESSION VWAP
    # ==========================================================

    def _calculate_session_vwap(
        self,
        bars
    ):

        if not bars:
            return None

        # ------------------------------------------------------
        # Use only current day's candles if date is available
        # ------------------------------------------------------

        last_date = bars[-1].get(
            "date"
        )

        cumulative_pv = 0.0
        cumulative_volume = 0.0

        for bar in bars:

            if (
                last_date is not None and
                bar.get("date") != last_date
            ):
                continue

            volume = (
                bar.get("volume", 0)
                or 0
            )

            if volume <= 0:
                continue

            typical_price = (
                bar["high"] +
                bar["low"] +
                bar["close"]
            ) / 3.0

            cumulative_pv += (
                typical_price *
                volume
            )

            cumulative_volume += volume

        if cumulative_volume <= 0:
            return None

        return (
            cumulative_pv /
            cumulative_volume
        )

    # ==========================================================
    # ENTRY SESSION
    # ==========================================================

    def _is_entry_session(
        self,
        hhmm
    ):

        # Morning
        if (
            930 <= hhmm <= 1130
        ):
            return True

        # Afternoon
        if (
            1330 <= hhmm <= 1445
        ):
            return True

        return False

    # ==========================================================
    # DAILY TRADE COUNTER
    # ==========================================================

    def _reset_daily_counter(
        self,
        now
    ):

        date = now.get(
            "date"
        )

        if date != self.current_date:

            self.current_date = date

            self.trades_today = 0

    # ==========================================================
    # RESET POSITION
    # ==========================================================

    def _reset_position_state(
        self
    ):

        self.side = None
        self.opt = None

        self.entry_price = None
        self.entry_underlying = None

        self.initial_stop = None

        self.partial_booked = False
        self.stop_to_breakeven = False

    # ==========================================================
    # STOP
    # ==========================================================

    def on_stop(
        self,
        ctx
    ):

        ctx.log(
            "Strategy stopped - flattening position"
        )

        ctx.flatten()

        self._reset_position_state()