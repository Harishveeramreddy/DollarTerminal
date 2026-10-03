from datetime import datetime, time


class Strategy:
    """
    NIFTY Monthly Futures -> Regime-Aware Intraday Options Strategy

    SIGNAL SOURCE:
        NIFTY current-month futures

    EXECUTION:
        Current-week nearest 1-step ITM CE / PE

    TIMEFRAME:
        5-minute

    MARKET REGIMES:

    1. TREND_BULL
       - ADX >= minimum
       - EMA5 > EMA9 > EMA21
       - Price above VWAP
       - Fresh EMA5/EMA9 bullish crossover

    2. TREND_BEAR
       - ADX >= minimum
       - EMA5 < EMA9 < EMA21
       - Price below VWAP
       - Fresh EMA5/EMA9 bearish crossover

    3. GAP_BULL
       - Significant gap up
       - Existing bullish EMA alignment
       - Price above VWAP
       - Breakout confirmation
       - Does NOT require fresh EMA crossover

    4. GAP_BEAR
       - Significant gap down
       - Existing bearish EMA alignment
       - Price below VWAP
       - Breakdown confirmation
       - Does NOT require fresh EMA crossover

    5. CHOP
       - Weak ADX / frequent EMA crossing
       - NO NEW TRADE

    6. FLAT
       - Low EMA separation
       - NO NEW TRADE


    OPTION:
        Nearest 1-step ITM option.

    RISK / EXIT:

        Initial SL:
            Signal candle structure + ATR buffer.

        R-MULTIPLE MANAGEMENT:

            +1R
                Move underlying stop to breakeven.

            +1.5R
                Book 50% if multiple lots are available.

            +2R
                Activate aggressive trailing.

            >2R
                No fixed target.
                Let trend continue and trail.

        TRAILING:

            CE:
                max(previous candle low, EMA9)

            PE:
                min(previous candle high, EMA9)

        REGIME:
            If trend becomes CHOP / FLAT,
            tighten protection instead of allowing
            the trade to reverse heavily.

        HARD EXIT:
            15:00 IST

    CAPITAL:
        80% available capital

    MAX TRADES:
        3 per day
    """

    # ============================================================
    # CONFIGURATION
    # ============================================================

    INTERVAL = "5m"

    FUT_EXPIRY = "current_month"
    OPTION_EXPIRY = "current_week"

    # ------------------------------------------------------------
    # Capital
    # ------------------------------------------------------------

    CAPITAL_FRACTION = 0.80

    NIFTY_LOT_SIZE = 65

    # ------------------------------------------------------------
    # Indicators
    # ------------------------------------------------------------

    EMA_FAST = 5
    EMA_MID = 9
    EMA_SLOW = 21

    ADX_PERIOD = 14
    ADX_MIN = 20.0

    # ------------------------------------------------------------
    # VWAP
    # ------------------------------------------------------------

    REQUIRE_VWAP = True

    # ------------------------------------------------------------
    # Candle quality
    # ------------------------------------------------------------

    BODY_MIN_RATIO = 0.40

    # Don't chase an already extended candle
    MAX_EXTENSION_PCT = 0.30

    # ------------------------------------------------------------
    # ATR
    # ------------------------------------------------------------

    ATR_PERIOD = 14

    # Initial stop gets a fraction of ATR beyond structure.
    ATR_STOP_MULTIPLIER = 0.25

    # Prevent ridiculously small/large underlying stops.
    MIN_STOP_POINTS = 8.0
    MAX_STOP_POINTS = 35.0

    # ------------------------------------------------------------
    # R-Multiple exit management
    # ------------------------------------------------------------

    BREAKEVEN_AT_R = 1.0

    PARTIAL_AT_R = 1.5

    AGGRESSIVE_TRAIL_AT_R = 2.0

    # ------------------------------------------------------------
    # Trailing buffer
    # ------------------------------------------------------------

    # Small ATR buffer prevents EMA9 from being too tight.
    TRAIL_ATR_BUFFER = 0.10

    # ------------------------------------------------------------
    # Gap detection
    # ------------------------------------------------------------

    GAP_THRESHOLD_PCT = 0.40

    # ------------------------------------------------------------
    # Flat detection
    # ------------------------------------------------------------

    MAX_EMA_COMPRESSION_PCT = 0.08

    # ------------------------------------------------------------
    # EMA chop detection
    # ------------------------------------------------------------

    CHOP_LOOKBACK = 6
    MAX_CROSS_COUNT = 2

    # ------------------------------------------------------------
    # Pullback
    # ------------------------------------------------------------

    PULLBACK_TOLERANCE_POINTS = 12.0

    # ------------------------------------------------------------
    # Trading sessions
    # ------------------------------------------------------------

    MORNING_START = time(9, 30)
    MORNING_END = time(11, 30)

    AFTERNOON_START = time(13, 30)
    AFTERNOON_END = time(14, 45)

    # ------------------------------------------------------------
    # Hard exit
    # ------------------------------------------------------------

    HARD_EXIT_HHMM = 1500

    # ------------------------------------------------------------
    # Maximum trades
    # ------------------------------------------------------------

    MAX_TRADES_PER_DAY = 3

    # ------------------------------------------------------------
    # Nearest 1-step ITM
    # ------------------------------------------------------------

    ITM_STEPS = 1

    # ============================================================
    # STATE
    # ============================================================

    def __init__(self):

        self.fut = None

        # Position
        self.position_side = None
        self.option_symbol = None
        self.option_exchange = None

        # Option entry
        self.entry_price = None

        # Underlying entry
        self.entry_underlying = None

        # Risk
        self.initial_stop = None
        self.risk_points = None

        # Dynamic stop
        self.current_stop = None

        # R management
        self.current_r = 0.0

        self.breakeven_enabled = False
        self.partial_booked = False
        self.aggressive_trailing = False

        # Quantity
        self.entry_qty = 0

        # Daily state
        self.trades_today = 0
        self.last_trade_date = None

        # Signal candle
        self.signal_candle_low = None
        self.signal_candle_high = None

        # Gap
        self.previous_day_close = None

        # Regime
        self.last_regime = None

    # ============================================================
    # UTILITY
    # ============================================================

    def _hhmm(self, ctx):

        now = ctx.now_ist()

        if isinstance(now, dict):

            if now.get("hhmm") is not None:
                return int(now["hhmm"])

            return int(now.get("hour", 0)) * 100 + int(now.get("minute", 0))

        return now.hour * 100 + now.minute

    # ------------------------------------------------------------

    def _session_date(self, ctx):

        ts = getattr(ctx, "now_ts", None)

        if ts is None:
            ts = getattr(ctx, "_now_ts", None)

        if ts is None:
            return None

        return datetime.fromtimestamp(float(ts)).date()

    # ------------------------------------------------------------

    def _inside_entry_window(self, ctx):

        hhmm = self._hhmm(ctx)

        morning = (
            self.MORNING_START.hour * 100 + self.MORNING_START.minute
        )

        morning_end = (
            self.MORNING_END.hour * 100 + self.MORNING_END.minute
        )

        afternoon = (
            self.AFTERNOON_START.hour * 100 + self.AFTERNOON_START.minute
        )

        afternoon_end = (
            self.AFTERNOON_END.hour * 100 + self.AFTERNOON_END.minute
        )

        return (
            morning <= hhmm <= morning_end
            or
            afternoon <= hhmm <= afternoon_end
        )

    # ------------------------------------------------------------

    def _reset_day_if_needed(self, ctx):

        today = self._session_date(ctx)

        if today is None:
            return

        if self.last_trade_date != today:

            self.trades_today = 0

            self.last_trade_date = today

            self.previous_day_close = None

    # ------------------------------------------------------------

    def _candle_body_ratio(self, bar):

        high = float(bar["high"])
        low = float(bar["low"])

        open_ = float(bar["open"])
        close = float(bar["close"])

        candle_range = high - low

        if candle_range <= 0:
            return 0.0

        return abs(close - open_) / candle_range

    # ------------------------------------------------------------

    def _is_bullish(self, bar):

        return (
            float(bar["close"])
            >
            float(bar["open"])
        )

    # ------------------------------------------------------------

    def _is_bearish(self, bar):

        return (
            float(bar["close"])
            <
            float(bar["open"])
        )

    # ============================================================
    # VWAP
    # ============================================================

    def _vwap(self, ctx, bars):

        """
        Prefer ctx.vwap() if available.

        Otherwise calculate session VWAP manually.
        """

        if hasattr(ctx, "vwap"):

            try:

                value = ctx.vwap(bars)

                if isinstance(value, (list, tuple)):

                    for item in reversed(value):

                        if item is not None:
                            return float(item)

                    return None

                if value is not None:
                    return float(value)

            except Exception:
                pass

        if not bars:
            return None

        total_pv = 0.0
        total_volume = 0.0

        today = ctx.now_ist().date()

        session_bars = []

        for b in bars:

            bar_date = b.get("date")

            if bar_date is None:

                session_bars.append(b)

                continue

            try:

                if hasattr(bar_date, "date"):

                    d = bar_date.date()

                else:

                    d = str(bar_date)[:10]

                if str(d) == str(today):

                    session_bars.append(b)

            except Exception:

                session_bars.append(b)

        if not session_bars:

            session_bars = bars

        for b in session_bars:

            high = float(b["high"])
            low = float(b["low"])
            close = float(b["close"])

            volume = float(
                b.get("volume", 0)
            )

            typical_price = (
                high + low + close
            ) / 3.0

            total_pv += (
                typical_price * volume
            )

            total_volume += volume

        if total_volume <= 0:

            return None

        return (
            total_pv
            /
            total_volume
        )

    # ============================================================
    # ATR
    # ============================================================

    def _atr(self, bars):

        """
        Manual ATR calculation.

        This avoids relying on a specific ctx.atr()
        implementation.

        Wilder-style ATR.
        """

        required = self.ATR_PERIOD + 1

        if len(bars) < required:
            return None

        highs = [
            float(x["high"])
            for x in bars
        ]

        lows = [
            float(x["low"])
            for x in bars
        ]

        closes = [
            float(x["close"])
            for x in bars
        ]

        true_ranges = []

        for i in range(1, len(bars)):

            high = highs[i]
            low = lows[i]

            previous_close = closes[i - 1]

            tr = max(
                high - low,
                abs(high - previous_close),
                abs(low - previous_close)
            )

            true_ranges.append(tr)

        if len(true_ranges) < self.ATR_PERIOD:
            return None

        # Initial ATR
        atr = sum(
            true_ranges[:self.ATR_PERIOD]
        ) / self.ATR_PERIOD

        # Wilder smoothing
        for tr in true_ranges[self.ATR_PERIOD:]:

            atr = (
                (
                    atr * (self.ATR_PERIOD - 1)
                )
                + tr
            ) / self.ATR_PERIOD

        return float(atr)

    # ============================================================
    # ADX
    # ============================================================

    def _adx(self, ctx, bars):

        if len(bars) < self.ADX_PERIOD + 5:
            return None

        try:

            values = None

            if hasattr(ctx, "adx"):

                values = ctx.adx(
                    bars,
                    self.ADX_PERIOD
                )

            elif hasattr(ctx, "talib"):

                values = ctx.talib.ADX(
                    bars,
                    timeperiod=self.ADX_PERIOD
                )

            if values:

                value = values[-1]

                if value is not None:

                    return float(value)

        except Exception:
            pass

        return None

    # ============================================================
    # EMA
    # ============================================================

    def _ema_values(self, ctx, bars):

        closes = [
            float(x["close"])
            for x in bars
        ]

        ema5 = ctx.ema(
            closes,
            self.EMA_FAST
        )

        ema9 = ctx.ema(
            closes,
            self.EMA_MID
        )

        ema21 = ctx.ema(
            closes,
            self.EMA_SLOW
        )

        return ema5, ema9, ema21

    # ============================================================
    # EMA CROSS COUNT
    # ============================================================

    def _cross_count(self, ctx, bars):

        if len(bars) < (
            self.CHOP_LOOKBACK
            +
            self.EMA_MID
        ):

            return 0

        closes = [
            float(x["close"])
            for x in bars
        ]

        ema5_values = ctx.ema(
            closes,
            self.EMA_FAST
        )

        ema9_values = ctx.ema(
            closes,
            self.EMA_MID
        )

        if (
            not ema5_values
            or not ema9_values
        ):

            return 0

        n = min(
            len(ema5_values),
            len(ema9_values),
            self.CHOP_LOOKBACK + 1
        )

        e5 = ema5_values[-n:]
        e9 = ema9_values[-n:]

        crosses = 0

        for i in range(1, len(e5)):

            prev_diff = (
                e5[i - 1]
                -
                e9[i - 1]
            )

            curr_diff = (
                e5[i]
                -
                e9[i]
            )

            if prev_diff == 0:
                continue

            if prev_diff * curr_diff < 0:

                crosses += 1

        return crosses

    # ============================================================
    # REGIME DETECTION
    # ============================================================

    def _detect_regime(
        self,
        ctx,
        bars,
        ema5,
        ema9,
        ema21,
        vwap,
        adx
    ):

        close = float(
            bars[-1]["close"]
        )

        # --------------------------------------------------------
        # EMA compression
        # --------------------------------------------------------

        if ema21 == 0:

            return "FLAT"

        ema_spread_pct = (
            abs(ema5 - ema21)
            /
            abs(ema21)
        ) * 100.0

        cross_count = self._cross_count(
            ctx,
            bars
        )

        # --------------------------------------------------------
        # Flat
        # --------------------------------------------------------

        if (
            ema_spread_pct
            <=
            self.MAX_EMA_COMPRESSION_PCT
        ):

            return "FLAT"

        # --------------------------------------------------------
        # Chop
        # --------------------------------------------------------

        if (
            adx is not None
            and
            adx < self.ADX_MIN
        ):

            return "CHOP"

        if cross_count >= self.MAX_CROSS_COUNT:

            return "CHOP"

        # --------------------------------------------------------
        # EMA alignment
        # --------------------------------------------------------

        bullish_alignment = (
            ema5 > ema9 > ema21
        )

        bearish_alignment = (
            ema5 < ema9 < ema21
        )

        # --------------------------------------------------------
        # VWAP
        # --------------------------------------------------------

        bullish_vwap = True
        bearish_vwap = True

        if (
            self.REQUIRE_VWAP
            and
            vwap is not None
        ):

            bullish_vwap = (
                close > vwap
            )

            bearish_vwap = (
                close < vwap
            )

        # --------------------------------------------------------
        # Gap
        # --------------------------------------------------------

        gap_pct = self._calculate_gap_pct(
            bars
        )

        if gap_pct is not None:

            if (
                gap_pct >= self.GAP_THRESHOLD_PCT
                and bullish_alignment
                and bullish_vwap
            ):

                return "GAP_BULL"

            if (
                gap_pct <= -self.GAP_THRESHOLD_PCT
                and bearish_alignment
                and bearish_vwap
            ):

                return "GAP_BEAR"

        # --------------------------------------------------------
        # Normal trend
        # --------------------------------------------------------

        if (
            bullish_alignment
            and
            bullish_vwap
        ):

            return "TREND_BULL"

        if (
            bearish_alignment
            and
            bearish_vwap
        ):

            return "TREND_BEAR"

        return "CHOP"

    # ============================================================
    # GAP
    # ============================================================

    def _calculate_gap_pct(self, bars):

        if len(bars) < 2:
            return None

        first = bars[0]

        today_open = float(
            first["open"]
        )

        previous_close = (
            self.previous_day_close
        )

        if previous_close is None:
            return None

        if previous_close == 0:
            return None

        return (
            (
                today_open
                -
                previous_close
            )
            /
            previous_close
        ) * 100.0

    # ============================================================
    # NORMAL BULL SIGNAL
    # ============================================================

    def _normal_bull_signal(
        self,
        bars,
        ema5,
        ema9,
        ema21,
        prev_ema5,
        prev_ema9,
        vwap
    ):

        bar = bars[-1]

        close = float(
            bar["close"]
        )

        fresh_cross = (
            prev_ema5 <= prev_ema9
            and
            ema5 > ema9
        )

        alignment = (
            ema5 > ema9 > ema21
        )

        ema9_rising = (
            ema9 > prev_ema9
        )

        price_confirmation = (
            close > ema21
        )

        vwap_confirmation = (
            True
            if vwap is None
            else close > vwap
        )

        bullish_candle = (
            self._is_bullish(bar)
        )

        body_ok = (
            self._candle_body_ratio(bar)
            >= self.BODY_MIN_RATIO
        )

        extension_pct = (
            abs(close - ema9)
            /
            abs(ema9)
        ) * 100.0

        not_overextended = (
            extension_pct
            <= self.MAX_EXTENSION_PCT
        )

        return (
            fresh_cross
            and alignment
            and ema9_rising
            and price_confirmation
            and vwap_confirmation
            and bullish_candle
            and body_ok
            and not_overextended
        )

    # ============================================================
    # NORMAL BEAR SIGNAL
    # ============================================================

    def _normal_bear_signal(
        self,
        bars,
        ema5,
        ema9,
        ema21,
        prev_ema5,
        prev_ema9,
        vwap
    ):

        bar = bars[-1]

        close = float(
            bar["close"]
        )

        fresh_cross = (
            prev_ema5 >= prev_ema9
            and
            ema5 < ema9
        )

        alignment = (
            ema5 < ema9 < ema21
        )

        ema9_falling = (
            ema9 < prev_ema9
        )

        price_confirmation = (
            close < ema21
        )

        vwap_confirmation = (
            True
            if vwap is None
            else close < vwap
        )

        bearish_candle = (
            self._is_bearish(bar)
        )

        body_ok = (
            self._candle_body_ratio(bar)
            >= self.BODY_MIN_RATIO
        )

        extension_pct = (
            abs(close - ema9)
            /
            abs(ema9)
        ) * 100.0

        not_overextended = (
            extension_pct
            <= self.MAX_EXTENSION_PCT
        )

        return (
            fresh_cross
            and alignment
            and ema9_falling
            and price_confirmation
            and vwap_confirmation
            and bearish_candle
            and body_ok
            and not_overextended
        )

    # ============================================================
    # GAP BULL SIGNAL
    # ============================================================

    def _gap_bull_signal(
        self,
        bars,
        ema5,
        ema9,
        ema21,
        prev_ema9,
        vwap
    ):

        if len(bars) < 3:
            return False

        bar = bars[-1]

        previous = bars[-2]

        close = float(
            bar["close"]
        )

        alignment = (
            ema5 > ema9 > ema21
        )

        # FIXED:
        # Previous version had a broken expression here.
        ema9_rising = (
            ema9 > prev_ema9
        )

        vwap_ok = (
            True
            if vwap is None
            else close > vwap
        )

        bullish_candle = (
            self._is_bullish(bar)
        )

        body_ok = (
            self._candle_body_ratio(bar)
            >= self.BODY_MIN_RATIO
        )

        breakout = (
            close
            >
            float(previous["high"])
        )

        extension_pct = (
            abs(close - ema9)
            /
            abs(ema9)
        ) * 100.0

        not_overextended = (
            extension_pct
            <= self.MAX_EXTENSION_PCT
        )

        return (
            alignment
            and ema9_rising
            and vwap_ok
            and bullish_candle
            and body_ok
            and breakout
            and not_overextended
        )

    # ============================================================
    # GAP BEAR SIGNAL
    # ============================================================

    def _gap_bear_signal(
        self,
        bars,
        ema5,
        ema9,
        ema21,
        prev_ema9,
        vwap
    ):

        if len(bars) < 3:
            return False

        bar = bars[-1]

        previous = bars[-2]

        close = float(
            bar["close"]
        )

        alignment = (
            ema5 < ema9 < ema21
        )

        ema9_falling = (
            ema9 < prev_ema9
        )

        vwap_ok = (
            True
            if vwap is None
            else close < vwap
        )

        bearish_candle = (
            self._is_bearish(bar)
        )

        body_ok = (
            self._candle_body_ratio(bar)
            >= self.BODY_MIN_RATIO
        )

        breakdown = (
            close
            <
            float(previous["low"])
        )

        extension_pct = (
            abs(close - ema9)
            /
            abs(ema9)
        ) * 100.0

        not_overextended = (
            extension_pct
            <= self.MAX_EXTENSION_PCT
        )

        return (
            alignment
            and ema9_falling
            and vwap_ok
            and bearish_candle
            and body_ok
            and breakdown
            and not_overextended
        )

    # ============================================================
    # OPTION SELECTION
    # ============================================================

    def _nearest_itm_option(
        self,
        ctx,
        option_type
    ):

        """
        Nearest 1-step ITM.

        CE example:

            NIFTY = 25,000
            step = 50

            CE = 24,950 CE

        PE example:

            NIFTY = 25,000
            step = 50

            PE = 25,050 PE

        Uses the existing framework adapter from
        the original script.
        """

        if hasattr(ctx, "nearest_itm"):

            return ctx.nearest_itm(
                option_type,
                expiry=self.OPTION_EXPIRY,
                strike_count=max(int(self.ITM_STEPS), 8)
            )

        if hasattr(
            ctx,
            "nearest_itm_option"
        ):

            return ctx.nearest_itm_option(
                option_type=option_type,
                expiry=self.OPTION_EXPIRY,
                steps=self.ITM_STEPS
            )

        if hasattr(
            ctx,
            "itm_option"
        ):

            return ctx.itm_option(
                option_type,
                expiry=self.OPTION_EXPIRY,
                steps=self.ITM_STEPS
            )

        raise RuntimeError(
            "Nearest ITM option API is not configured. "
            "Implement ctx.nearest_itm_option() or "
            "ctx.itm_option() for your Upstox option-chain adapter."
        )

    # ============================================================
    # ENTER POSITION
    # ============================================================

    def _enter(
        self,
        ctx,
        side,
        signal_bar,
        bars
    ):

        if (
            self.trades_today
            >=
            self.MAX_TRADES_PER_DAY
        ):

            return

        option = self._nearest_itm_option(
            ctx,
            side
        )

        if not option:
            return

        option_symbol = option["symbol"]

        option_exchange = option.get(
            "exchange",
            "NSE"
        )

        premium = float(
            ctx.ltp(
                option_symbol,
                option_exchange
            )
            or 0
        )

        if premium <= 0:
            return

        lotsize = (
            option.get("lotsize")
            or self.NIFTY_LOT_SIZE
        )

        sized = ctx.size_lots(
            premium,
            lotsize,
            self.CAPITAL_FRACTION
        )

        qty = int(sized.get("qty") or 0)

        if int(sized.get("lots") or 0) < 1 or qty <= 0:
            return

        # --------------------------------------------------------
        # ATR
        # --------------------------------------------------------

        atr = self._atr(bars)

        if atr is None:
            return

        # --------------------------------------------------------
        # Signal candle structure
        # --------------------------------------------------------

        signal_low = float(
            signal_bar["low"]
        )

        signal_high = float(
            signal_bar["high"]
        )

        underlying_entry = float(
            signal_bar["close"]
        )

        # --------------------------------------------------------
        # Initial stop
        #
        # CE:
        # signal candle low - ATR buffer
        #
        # PE:
        # signal candle high + ATR buffer
        # --------------------------------------------------------

        atr_buffer = (
            atr
            *
            self.ATR_STOP_MULTIPLIER
        )

        atr_buffer = max(
            atr_buffer,
            1.0
        )

        if side == "CE":

            structure_stop = (
                signal_low
                -
                atr_buffer
            )

            raw_risk = (
                underlying_entry
                -
                structure_stop
            )

        else:

            structure_stop = (
                signal_high
                +
                atr_buffer
            )

            raw_risk = (
                structure_stop
                -
                underlying_entry
            )

        # --------------------------------------------------------
        # Clamp initial risk
        # --------------------------------------------------------

        risk_points = max(
            raw_risk,
            self.MIN_STOP_POINTS
        )

        risk_points = min(
            risk_points,
            self.MAX_STOP_POINTS
        )

        # Rebuild stop using final risk.
        # This ensures R calculations remain consistent.
        if side == "CE":

            initial_stop = (
                underlying_entry
                -
                risk_points
            )

        else:

            initial_stop = (
                underlying_entry
                +
                risk_points
            )

        # --------------------------------------------------------
        # Subscribe
        # --------------------------------------------------------

        ctx.subscribe(
            option_symbol,
            option_exchange
        )

        # --------------------------------------------------------
        # Execute
        # --------------------------------------------------------

        ctx.buy(
            option_symbol,
            option_exchange,
            qty
        )

        # --------------------------------------------------------
        # Store state
        # --------------------------------------------------------

        self.position_side = side

        self.option_symbol = option_symbol

        self.option_exchange = option_exchange

        self.entry_price = premium

        self.entry_underlying = (
            underlying_entry
        )

        self.initial_stop = (
            initial_stop
        )

        self.current_stop = (
            initial_stop
        )

        self.risk_points = (
            risk_points
        )

        self.current_r = 0.0

        self.breakeven_enabled = False

        self.partial_booked = False

        self.aggressive_trailing = False

        self.entry_qty = int(qty)

        self.signal_candle_low = (
            signal_low
        )

        self.signal_candle_high = (
            signal_high
        )

        self.trades_today += 1

    # ============================================================
    # CALCULATE R
    # ============================================================

    def _calculate_r(
        self,
        underlying_close
    ):

        if (
            self.entry_underlying is None
            or
            self.risk_points is None
            or
            self.risk_points <= 0
        ):

            return 0.0

        if self.position_side == "CE":

            favorable_move = (
                underlying_close
                -
                self.entry_underlying
            )

        else:

            favorable_move = (
                self.entry_underlying
                -
                underlying_close
            )

        return (
            favorable_move
            /
            self.risk_points
        )

    # ============================================================
    # TRAILING STOP
    # ============================================================

    def _calculate_trailing_stop(
        self,
        bars,
        ema9,
        atr,
        aggressive=False
    ):

        if len(bars) < 2:
            return None

        previous_bar = bars[-2]

        previous_low = float(
            previous_bar["low"]
        )

        previous_high = float(
            previous_bar["high"]
        )

        if aggressive:

            atr_buffer = (
                atr
                *
                self.TRAIL_ATR_BUFFER
            )

        else:

            atr_buffer = 0.0

        if self.position_side == "CE":

            ema_trail = (
                ema9
                -
                atr_buffer
            )

            # For CE, use the tighter/higher
            # protective level.
            trail = max(
                previous_low,
                ema_trail
            )

            return trail

        else:

            ema_trail = (
                ema9
                +
                atr_buffer
            )

            # For PE, use the tighter/lower
            # protective level.
            trail = min(
                previous_high,
                ema_trail
            )

            return trail

    # ============================================================
    # POSITION MANAGEMENT
    # ============================================================

    def _manage_position(
        self,
        ctx,
        bars,
        ema5,
        ema9,
        ema21,
        vwap,
        adx
    ):

        if not self.position_side:
            return

        if not self.option_symbol:
            return

        option_ltp = float(
            ctx.ltp(
                self.option_symbol,
                self.option_exchange
            )
            or 0
        )

        if option_ltp <= 0:
            return

        underlying_close = float(
            bars[-1]["close"]
        )

        # --------------------------------------------------------
        # ATR
        # --------------------------------------------------------

        atr = self._atr(bars)

        if atr is None:
            return

        # --------------------------------------------------------
        # Current R
        # --------------------------------------------------------

        current_r = self._calculate_r(
            underlying_close
        )

        self.current_r = current_r

        # --------------------------------------------------------
        # INITIAL STOP
        # --------------------------------------------------------

        if self.position_side == "CE":

            if (
                underlying_close
                <= self.current_stop
            ):

                ctx.flatten()

                self._clear_position()

                return

        else:

            if (
                underlying_close
                >= self.current_stop
            ):

                ctx.flatten()

                self._clear_position()

                return

        # ========================================================
        # 1R -> BREAKEVEN
        # ========================================================

        if (
            current_r
            >=
            self.BREAKEVEN_AT_R
        ):

            self.breakeven_enabled = True

            if self.position_side == "CE":

                self.current_stop = max(
                    self.current_stop,
                    self.entry_underlying
                )

            else:

                self.current_stop = min(
                    self.current_stop,
                    self.entry_underlying
                )

        # ========================================================
        # 1.5R -> PARTIAL PROFIT
        # ========================================================

        if (
            current_r
            >=
            self.PARTIAL_AT_R
            and
            not self.partial_booked
        ):

            position = ctx.position()

            qty = int(
                position.get(
                    "qty",
                    self.entry_qty
                )
            )

            if qty > 1:

                partial_qty = qty // 2

                if partial_qty > 0:

                    ctx.sell(
                        self.option_symbol,
                        self.option_exchange,
                        partial_qty
                    )

                    self.partial_booked = True

            else:

                # One lot cannot be partially booked.
                # Keep full position and trail.
                self.partial_booked = True

        # ========================================================
        # 2R -> AGGRESSIVE TRAILING
        # ========================================================

        if (
            current_r
            >=
            self.AGGRESSIVE_TRAIL_AT_R
        ):

            self.aggressive_trailing = True

        # ========================================================
        # REGIME CHECK WHILE IN TRADE
        # ========================================================

        regime = self._detect_regime(
            ctx,
            bars,
            ema5,
            ema9,
            ema21,
            vwap,
            adx
        )

        self.last_regime = regime

        # ========================================================
        # TRAILING STOP
        # ========================================================

        # Start meaningful trailing after 1.5R.
        if current_r >= self.PARTIAL_AT_R:

            trailing_stop = (
                self._calculate_trailing_stop(
                    bars,
                    ema9,
                    atr,
                    self.aggressive_trailing
                )
            )

            if trailing_stop is not None:

                if self.position_side == "CE":

                    # Stop only moves upward.
                    self.current_stop = max(
                        self.current_stop,
                        trailing_stop
                    )

                else:

                    # Stop only moves downward.
                    self.current_stop = min(
                        self.current_stop,
                        trailing_stop
                    )

        # ========================================================
        # CHOP / FLAT
        # ========================================================

        if regime in (
            "CHOP",
            "FLAT"
        ):

            # Do not immediately close a winning trade.
            #
            # Instead tighten protection using
            # EMA9 / previous candle structure.

            tight_stop = (
                self._calculate_trailing_stop(
                    bars,
                    ema9,
                    atr,
                    True
                )
            )

            if tight_stop is not None:

                if self.position_side == "CE":

                    self.current_stop = max(
                        self.current_stop,
                        tight_stop
                    )

                else:

                    self.current_stop = min(
                        self.current_stop,
                        tight_stop
                    )

        # ========================================================
        # OPPOSITE TREND
        # ========================================================

        if self.position_side == "CE":

            if regime == "TREND_BEAR":

                ctx.flatten()

                self._clear_position()

                return

        else:

            if regime == "TREND_BULL":

                ctx.flatten()

                self._clear_position()

                return

        # ========================================================
        # EMA / STRUCTURE TRAILING EXIT
        # ========================================================

        if self.position_side == "CE":

            if (
                underlying_close
                <=
                self.current_stop
            ):

                ctx.flatten()

                self._clear_position()

                return

        else:

            if (
                underlying_close
                >=
                self.current_stop
            ):

                ctx.flatten()

                self._clear_position()

                return

        # ========================================================
        # HARD EMA FAILURE
        #
        # Only use this after the trade has reached 1.5R.
        #
        # This avoids killing a trade too early because of a
        # temporary EMA fluctuation.
        # ========================================================

        if current_r >= self.PARTIAL_AT_R:

            if self.position_side == "CE":

                if (
                    ema5 < ema9
                    and
                    underlying_close < ema9
                ):

                    ctx.flatten()

                    self._clear_position()

                    return

            else:

                if (
                    ema5 > ema9
                    and
                    underlying_close > ema9
                ):

                    ctx.flatten()

                    self._clear_position()

                    return

    # ============================================================
    # CLEAR POSITION
    # ============================================================

    def _clear_position(self):

        self.position_side = None

        self.option_symbol = None

        self.option_exchange = None

        self.entry_price = None

        self.entry_underlying = None

        self.initial_stop = None

        self.current_stop = None

        self.risk_points = None

        self.current_r = 0.0

        self.breakeven_enabled = False

        self.partial_booked = False

        self.aggressive_trailing = False

        self.entry_qty = 0

        self.signal_candle_low = None

        self.signal_candle_high = None

    # ============================================================
    # MAIN BAR HANDLER
    # ============================================================

    def on_bar(
        self,
        ctx,
        tick
    ):

        self._reset_day_if_needed(
            ctx
        )

        # ========================================================
        # HARD EXIT
        # ========================================================

        if (
            self._hhmm(ctx)
            >=
            self.HARD_EXIT_HHMM
        ):

            if self.position_side:

                ctx.flatten()

                self._clear_position()

            return

        # ========================================================
        # GET FUTURES
        # ========================================================

        if not self.fut:
            return

        # ========================================================
        # GET CLOSED 5-MINUTE BARS
        # ========================================================

        bars = ctx.closed_bars(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL
        )

        if not bars:
            return

        if len(bars) < 50:
            return

        # ========================================================
        # EMA
        # ========================================================

        closes = [
            float(x["close"])
            for x in bars
        ]

        ema5_values = ctx.ema(
            closes,
            self.EMA_FAST
        )

        ema9_values = ctx.ema(
            closes,
            self.EMA_MID
        )

        ema21_values = ctx.ema(
            closes,
            self.EMA_SLOW
        )

        if (
            not ema5_values
            or not ema9_values
            or not ema21_values
        ):

            return

        ema5 = float(
            ema5_values[-1]
        )

        ema9 = float(
            ema9_values[-1]
        )

        ema21 = float(
            ema21_values[-1]
        )

        prev_ema5 = float(
            ema5_values[-2]
        )

        prev_ema9 = float(
            ema9_values[-2]
        )

        # ========================================================
        # VWAP
        # ========================================================

        vwap = self._vwap(
            ctx,
            bars
        )

        # ========================================================
        # ADX
        # ========================================================

        adx = self._adx(
            ctx,
            bars
        )

        # ========================================================
        # MANAGE EXISTING POSITION FIRST
        # ========================================================

        if self.position_side:

            self._manage_position(
                ctx,
                bars,
                ema5,
                ema9,
                ema21,
                vwap,
                adx
            )

            return

        # ========================================================
        # NO NEW ENTRIES AFTER LIMIT
        # ========================================================

        if (
            self.trades_today
            >=
            self.MAX_TRADES_PER_DAY
        ):

            return

        # ========================================================
        # ENTRY TIME
        # ========================================================

        if not self._inside_entry_window(ctx):

            return

        # ========================================================
        # DETECT MARKET REGIME
        # ========================================================

        regime = self._detect_regime(
            ctx,
            bars,
            ema5,
            ema9,
            ema21,
            vwap,
            adx
        )

        self.last_regime = regime

        # ========================================================
        # CHOP / FLAT
        # ========================================================

        if regime in (
            "CHOP",
            "FLAT"
        ):

            return

        # ========================================================
        # CURRENT SIGNAL CANDLE
        # ========================================================

        signal_bar = bars[-1]

        # ========================================================
        # NORMAL BULLISH TREND
        # ========================================================

        if regime == "TREND_BULL":

            signal = (
                self._normal_bull_signal(
                    bars,
                    ema5,
                    ema9,
                    ema21,
                    prev_ema5,
                    prev_ema9,
                    vwap
                )
            )

            if signal:

                self._enter(
                    ctx,
                    "CE",
                    signal_bar,
                    bars
                )

                return

        # ========================================================
        # NORMAL BEARISH TREND
        # ========================================================

        if regime == "TREND_BEAR":

            signal = (
                self._normal_bear_signal(
                    bars,
                    ema5,
                    ema9,
                    ema21,
                    prev_ema5,
                    prev_ema9,
                    vwap
                )
            )

            if signal:

                self._enter(
                    ctx,
                    "PE",
                    signal_bar,
                    bars
                )

                return

        # ========================================================
        # GAP-UP CONTINUATION
        # ========================================================

        if regime == "GAP_BULL":

            signal = (
                self._gap_bull_signal(
                    bars,
                    ema5,
                    ema9,
                    ema21,
                    prev_ema9,
                    vwap
                )
            )

            if signal:

                self._enter(
                    ctx,
                    "CE",
                    signal_bar,
                    bars
                )

                return

        # ========================================================
        # GAP-DOWN CONTINUATION
        # ========================================================

        if regime == "GAP_BEAR":

            signal = (
                self._gap_bear_signal(
                    bars,
                    ema5,
                    ema9,
                    ema21,
                    prev_ema9,
                    vwap
                )
            )

            if signal:

                self._enter(
                    ctx,
                    "PE",
                    signal_bar,
                    bars
                )

                return

    # ============================================================
    # RUNNER HOOKS
    # ============================================================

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

    def on_tick(self, ctx, tick):

        if not self.fut:
            return

        if tick.get("symbol") != self.fut["symbol"]:
            return

        closed = ctx.on_bar(
            tick,
            self.INTERVAL
        )

        if not closed:
            return

        self.on_bar(
            ctx,
            tick
        )

    def on_stop(self, ctx):

        ctx.log(
            "Strategy stopped - flattening position"
        )

        ctx.flatten()

        self._clear_position()