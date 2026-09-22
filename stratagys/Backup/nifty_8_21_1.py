class Strategy:
    """
    EMA 8 / EMA 21 Trend Strategy

    Signals use the current-month NIFTY future. Entries buy options from
    the current weekly expiry (Tuesday for NIFTY).

    ENTRY CE:
      * EMA8 crosses above EMA21
      * Current candle bullish
      * Candle body > upper wick
      * Candle body > lower wick
      * Buy highest OI ITM CE

    ENTRY PE:
      * EMA8 crosses below EMA21
      * Current candle bearish
      * Candle body > upper wick
      * Candle body > lower wick
      * Buy highest OI ITM PE

    EXIT CE:
      * EMA5 crosses below EMA8

    EXIT PE:
      * EMA5 crosses above EMA8

    SIZE:
      * 80% of available capital
      * Lot size = 65

    HARD EXIT:
      * 15:15 IST
    """

    INTERVAL = "5m"

    EMA_FAST = 5
    EMA_ENTRY = 8
    EMA_TREND = 21

    CAPITAL_FRACTION = 0.80
    HARD_EXIT_HHMM = 1515

    FUT_EXPIRY = "current_month"
    EXPIRY = "current_week"
    LOT_SIZE = 65

    def __init__(self):
        self.fut = None
        self.side = None
        self.opt = None

    def on_start(self, ctx):

        self.fut = ctx.futures(self.FUT_EXPIRY)

        if not self.fut:
            ctx.log("No monthly future found")
            return

        ctx.subscribe(
            self.fut["symbol"],
            self.fut["exchange"]
        )

        ctx.log(
            "Watching %s"
            % self.fut["symbol"]
        )

    def on_tick(self, ctx, tick):

        if not self.fut:
            return

        if tick.get("symbol") != self.fut["symbol"]:
            return

        now = ctx.now_ist()

        # Hard Exit
        if now["hhmm"] >= self.HARD_EXIT_HHMM:

            if ctx.position():

                ctx.log(
                    "15:15 Hard Exit - Closing all positions"
                )

                ctx.flatten()

                self.side = None
                self.opt = None

            return

        closed = ctx.on_bar(
            tick,
            self.INTERVAL
        )

        if not closed:
            return

        bars = ctx.closed_bars(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL
        )

        if len(bars) < self.EMA_TREND + 5:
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
            return

        candle = bars[-1]

        o = candle["open"]
        c = candle["close"]
        h = candle["high"]
        l = candle["low"]

        e5 = ema5[-1]
        e51 = ema5[-2]

        e8 = ema8[-1]
        e81 = ema8[-2]

        e21 = ema21[-1]
        e211 = ema21[-2]

        # Candle Structure

        body = abs(c - o)

        upper_wick = h - max(o, c)

        lower_wick = min(o, c) - l

        strong_bullish = (
            c > o and
            body > upper_wick and
            body > lower_wick
        )

        strong_bearish = (
            c < o and
            body > upper_wick and
            body > lower_wick
        )

        ctx.log(
            "Close=%.2f EMA5=%.2f EMA8=%.2f EMA21=%.2f"
            % (c, e5, e8, e21)
        )

        # EXIT CONDITIONS

        if ctx.position():

            if self.side == "CE":

                exit_ce = (
                    e51 >= ema8[-2] and
                    e5 < e8
                )

                if exit_ce:

                    ctx.log(
                        "EXIT CE : EMA5 crossed below EMA8"
                    )

                    ctx.flatten()

                    self.side = None
                    self.opt = None

                return

            if self.side == "PE":

                exit_pe = (
                    e51 <= ema8[-2] and
                    e5 > e8
                )

                if exit_pe:

                    ctx.log(
                        "EXIT PE : EMA5 crossed above EMA8"
                    )

                    ctx.flatten()

                    self.side = None
                    self.opt = None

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

        if bullish_cross and strong_bullish:

            self._enter(ctx, "CE")

        elif bearish_cross and strong_bearish:

            self._enter(ctx, "PE")

    def _enter(self, ctx, option_type):

        pick = ctx.highest_oi(
            option_type,
            expiry=self.EXPIRY
        )

        if not pick:

            ctx.log(
                "No highest OI option found"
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

        available = ctx.available_cash()

        budget = available * self.CAPITAL_FRACTION

        cost_per_lot = premium * self.LOT_SIZE

        lots = int(budget // cost_per_lot)

        if lots < 1:

            ctx.log(
                "Insufficient funds for one lot"
            )

            return

        qty = lots * self.LOT_SIZE

        ctx.buy(
            pick["symbol"],
            pick["exchange"],
            qty
        )

        ctx.subscribe(
            pick["symbol"],
            pick["exchange"]
        )

        self.side = option_type
        self.opt = pick

        ctx.log(
            "ENTRY %s | Symbol=%s | Strike=%s | "
            "OI=%s | Lots=%d | Qty=%d"
            % (
                option_type,
                pick["symbol"],
                pick.get("strike"),
                pick.get("oi"),
                lots,
                qty
            )
        )

    def on_stop(self, ctx):

        ctx.log(
            "Strategy stopped - closing positions"
        )

        ctx.flatten()

        self.side = None
        self.opt = None