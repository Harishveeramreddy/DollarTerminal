class Strategy:
    """
    EMA 8 / EMA 21 Trend Strategy (5-minute NIFTY futures)

    Signals use the current-month NIFTY future on 5-minute candles. Entries
    buy options from the current weekly expiry (Tuesday for NIFTY).

    ENTRY CE:
      * EMA8 crosses above EMA21
      * Candle closes above both EMA8 and EMA21
      * Buy the nearest ITM CE

    ENTRY PE:
      * EMA8 crosses below EMA21
      * Candle closes below both EMA8 and EMA21
      * Buy the nearest ITM PE

    EXIT (after entry, until target is hit):
      * Option premium is checked every MONITOR_SEC seconds (not per candle)
      * Premium gains >= POINTS_TARGET points: sell PARTIAL_EXIT_PCT% of lots
      * Premium falls STOP_LOSS_PCT% below entry: sell everything
    * EMA5 crosses back over EMA8 (CE: below, PE: above) on a 5m close:
        sell everything

        EXIT (remaining lots after the partial exit, 5-minute candle mode):
            * EMA5 crosses back over EMA8 on a 5m close, OR
      * Option premium returns to the entry (buy) price

    SIZE:
      * 80% of available capital
      * Lot size = 65

    HARD EXIT:
      * Uses the exit time configured in Index and Timings
    """

    INTERVAL = "5m"

    EMA_FAST = 5
    EMA_ENTRY = 8
    EMA_TREND = 21

    CAPITAL_FRACTION = 0.80

    FUT_EXPIRY = "current_month"
    EXPIRY = "current_week"
    LOT_SIZE = 65
    OPTION_STRIKE_COUNT = 15

    POINTS_TARGET = 10.0
    STOP_LOSS_PCT = -10.0

    # Share of lots sold when the target is hit; the rest runs to EMA/breakeven.
    PARTIAL_EXIT_PCT = 80

    # Minimum gap between target/SL checks until the target is hit.
    MONITOR_SEC = 10

    # Broker/exchange freeze limits reject a single order above this many
    # lots — split anything larger into multiple orders of this size or less.
    MAX_LOTS_PER_ORDER = 20

    def __init__(self):
        self.fut = None
        self.side = None
        self.opt = None
        self.entry_px = None
        self.phase = None
        self.last_check = None

    def _reset_state(self):

        self.side = None
        self.opt = None
        self.entry_px = None
        self.phase = None
        self.last_check = None

    def _monitor_due(self, ctx):

        now = ctx.now_ist()
        secs = now["hour"] * 3600 + now["minute"] * 60 + now["second"]

        if (
            self.last_check is not None and
            0 <= secs - self.last_check < self.MONITOR_SEC
        ):
            return False

        self.last_check = secs

        return True

    def on_start(self, ctx):

        self.fut = ctx.futures(self.FUT_EXPIRY)

        if not self.fut:
            ctx.log("No monthly future found")
            return

        ctx.subscribe(
            self.fut["symbol"],
            self.fut["exchange"]
        )

        # Seed EMA history immediately so we don't have to wait for
        # ~1 hour of live 5m bars to build up before the first signal.
        history = ctx.candles(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL,
            days=5
        )

        ctx.log(
            "Watching %s | pulled %d history bars"
            % (self.fut["symbol"], len(history))
        )

        ctx.log(
            "available cash Rs %.2f (will use %.0f%% per entry)"
            % (ctx.available_cash(), self.CAPITAL_FRACTION * 100)
        )

    def on_tick(self, ctx, tick):

        if not self.fut:
            return

        now = ctx.now_ist()

        # Hard Exit
        if now["hhmm"] >= ctx.exit_hhmm:

            if ctx.position():

                ctx.log(
                    "Configured hard exit - closing all positions"
                )

                self._exit_position(ctx)

                self._reset_state()

            return

        if ctx.position() and self.phase == "FULL":

            if self._monitor_due(ctx):

                if self._exit_stop_loss(ctx):
                    return

                if self._exit_points_target(ctx):
                    return

        elif ctx.position() and self.phase == "RUNNER":

            if self._exit_breakeven(ctx):
                return

        if tick.get("symbol") != self.fut["symbol"]:
            return

        closed = ctx.on_bar(
            tick,
            self.INTERVAL
        )

        if not closed:
            return

        ctx.log(
            "bar close O=%.2f H=%.2f L=%.2f C=%.2f"
            % (closed["open"], closed["high"], closed["low"], closed["close"])
        )

        bars = ctx.closed_bars(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL
        )

        if len(bars) < self.EMA_TREND + 5:

            ctx.log(
                "checking data : only %d/%d bars available, waiting for more history"
                % (len(bars), self.EMA_TREND + 5)
            )

            return

        closes = [b["close"] for b in bars]

        ema5 = ctx.ema(closes, self.EMA_FAST)
        ema8 = ctx.ema(closes, self.EMA_ENTRY)
        ema21 = ctx.ema(closes, self.EMA_TREND)

        if (
            ema5[-1] is None or
            ema5[-2] is None or
            ema8[-1] is None or
            ema8[-2] is None or
            ema21[-1] is None or
            ema21[-2] is None
        ):
            ctx.log("checking data : EMA values still warming up")
            return

        candle = bars[-1]

        c = candle["close"]

        e5 = ema5[-1]
        e51 = ema5[-2]

        e8 = ema8[-1]
        e81 = ema8[-2]

        e21 = ema21[-1]
        e211 = ema21[-2]

        ctx.log(
            "bar close C=%.2f EMA5=%.2f EMA8=%.2f EMA21=%.2f (checking crossover)"
            % (c, e5, e8, e21)
        )

        # EXIT CONDITIONS (EMA5 / EMA8 crossover)

        if ctx.position():

            ctx.log(
                "checking exit setup : side=%s EMA5=%.2f EMA8=%.2f"
                % (self.side, e5, e8)
            )

            if self.side == "CE":

                exit_ce = (
                    e51 >= e81 and
                    e5 < e8
                )

                if exit_ce:

                    ctx.log(
                        "EXIT CE : EMA5 crossed below EMA8 - placing sell order"
                    )

                    self._exit_position(ctx)

                    self._reset_state()

                return

            if self.side == "PE":

                exit_pe = (
                    e51 <= e81 and
                    e5 > e8
                )

                if exit_pe:

                    ctx.log(
                        "EXIT PE : EMA5 crossed above EMA8 - placing sell order"
                    )

                    self._exit_position(ctx)

                    self._reset_state()

                return

        # ENTRY CONDITIONS

        bullish_cross = (
            e81 <= e211 and
            e8 > e21
        )

        bearish_cross = (
            e81 >= e211 and
            e8 < e21
        )

        close_above_both = c > e8 and c > e21
        close_below_both = c < e8 and c < e21

        ctx.log(
            "checking ema crossover : bullish_cross=%s bearish_cross=%s "
            "close_above_both=%s close_below_both=%s"
            % (bullish_cross, bearish_cross, close_above_both, close_below_both)
        )

        if bullish_cross and close_above_both:

            ctx.log("decision : CE entry conditions met")

            self._enter(ctx, "CE")

        elif bearish_cross and close_below_both:

            ctx.log("decision : PE entry conditions met")

            self._enter(ctx, "PE")

        else:

            ctx.log("decision : no entry, conditions not met")

    def _exit_stop_loss(self, ctx):

        if not self.opt or self.entry_px is None or self.entry_px <= 0:
            return False

        ltp = ctx.ltp(
            self.opt["symbol"],
            self.opt["exchange"]
        )

        if not ltp or ltp <= 0:
            return False

        pnl_pct = (ltp - self.entry_px) / self.entry_px * 100.0

        if pnl_pct > self.STOP_LOSS_PCT:
            return False

        ctx.log(
            "EXIT %s : stop-loss hit (%.2f%% <= %.2f%%) - placing sell order"
            % (self.side, pnl_pct, self.STOP_LOSS_PCT)
        )

        self._exit_position(ctx)

        self._reset_state()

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

        if gain < self.POINTS_TARGET:
            return False

        total_lots = ctx.position(symbol, exchange) // self.LOT_SIZE
        exit_lots = total_lots * self.PARTIAL_EXIT_PCT // 100

        if exit_lots < 1:

            ctx.log(
                "EXIT %s : premium gained %.2f points (target %.2f), "
                "too few lots to split - placing sell order"
                % (self.side, gain, self.POINTS_TARGET)
            )

            self._exit_position(ctx)

            self._reset_state()

            return True

        ctx.log(
            "TARGET %s : premium gained %.2f points (target %.2f) - "
            "selling %d of %d lots, rest runs on 5m candles"
            % (self.side, gain, self.POINTS_TARGET, exit_lots, total_lots)
        )

        self._place_order(ctx, "SELL", symbol, exchange, exit_lots, self.LOT_SIZE)

        self.phase = "RUNNER"

        return True

    def _exit_breakeven(self, ctx):

        if not self.opt or self.entry_px is None:
            return False

        ltp = ctx.ltp(
            self.opt["symbol"],
            self.opt["exchange"]
        )

        if not ltp or ltp > self.entry_px:
            return False

        ctx.log(
            "EXIT %s : premium back to buy price (%.2f <= %.2f) - placing sell order"
            % (self.side, ltp, self.entry_px)
        )

        self._exit_position(ctx)

        self._reset_state()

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

    def _exit_position(self, ctx):

        if not self.opt:
            ctx.flatten()
            return

        symbol = self.opt["symbol"]
        exchange = self.opt["exchange"]

        qty = ctx.position(symbol, exchange)

        if qty <= 0:
            return

        lots = qty // self.LOT_SIZE
        remainder = qty % self.LOT_SIZE

        if lots:
            self._place_order(ctx, "SELL", symbol, exchange, lots, self.LOT_SIZE)

        if remainder:

            ctx.log(
                "WARN : position qty %d is not a multiple of lot size %d, "
                "selling remainder %d separately"
                % (qty, self.LOT_SIZE, remainder)
            )

            ctx.sell(symbol, exchange, remainder)

    def _enter(self, ctx, option_type):

        pick = ctx.nearest_itm(
            option_type,
            expiry=self.EXPIRY,
            strike_count=self.OPTION_STRIKE_COUNT
        )

        if not pick:

            ctx.log(
                "No priced ITM %s found for %s (strike_count=%d); "
                "entry skipped. Check broker quotes, login and expiry data."
                % (option_type, self.EXPIRY, self.OPTION_STRIKE_COUNT)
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

        if premium <= 0:

            ctx.log(
                "No usable premium for %s" % pick["symbol"]
            )

            return

        available = ctx.available_cash()

        budget = available * self.CAPITAL_FRACTION

        cost_per_lot = premium * self.LOT_SIZE

        lots = int(budget // cost_per_lot)

        ctx.log(
            "checking capital : available=%.2f budget=%.2f premium=%.2f "
            "cost_per_lot=%.2f -> lots=%d"
            % (available, budget, premium, cost_per_lot, lots)
        )

        if lots < 1:

            ctx.log(
                "Insufficient funds for one lot"
            )

            return

        qty = lots * self.LOT_SIZE

        self._place_order(ctx, "BUY", pick["symbol"], pick["exchange"], lots, self.LOT_SIZE)

        ctx.subscribe(
            pick["symbol"],
            pick["exchange"]
        )

        self.side = option_type
        self.opt = pick
        self.entry_px = premium
        self.phase = "FULL"
        self.last_check = None

        ctx.log(
            "ENTRY %s | Symbol=%s | Strike=%s | "
            "Premium=%.2f | Lots=%d | Qty=%d"
            % (
                option_type,
                pick["symbol"],
                pick.get("strike"),
                premium,
                lots,
                qty
            )
        )

    def on_stop(self, ctx):

        ctx.log(
            "Strategy stopped - closing positions"
        )

        self._exit_position(ctx)

        self._reset_state()