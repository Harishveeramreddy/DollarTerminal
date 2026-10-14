from datetime import datetime, timedelta, timezone

_IST = timezone(timedelta(hours=5, minutes=30))


class Strategy:
    """
    15-minute Opening Range Breakout (NIFTY futures, 5-minute candles)

    Opening range = high/low of the 9:15-9:30 candles. Entries buy options
    from the current weekly expiry (nearest ITM).

    ENTRY CE:
      * A 5m candle's body crosses the range high (open <= high < close)
      * Buy the nearest ITM CE

    ENTRY PE:
      * A 5m candle's body crosses the range low (close < low <= open)
      * Buy the nearest ITM PE

    ENTRY WINDOW:
      * First candle checked is 9:30-9:35, last is the one closing at 11:30
      * One trade per day; after 11:30 only an open trade is managed

    EXIT (until target is hit):
      * Premium checked every MONITOR_SEC seconds (not per candle)
      * Premium gains >= POINTS_TARGET points: sell PARTIAL_EXIT_PCT% of lots
      * Premium falls STOP_LOSS_PCT% below entry: sell everything
      * EMA5 crosses EMA9 against the trade on a 5m close: sell everything

    EXIT (remaining lots after the partial exit):
      * EMA5 crosses EMA9 against the trade on a 5m close, OR
      * Option premium returns to the entry (buy) price

    SIZE:
      * 80% of available capital
      * Lot size = 65

    HARD EXIT:
      * Uses the exit time configured in Index and Timings
    """

    INTERVAL = "5m"
    BAR_MINUTES = 5

    EMA_FAST = 5
    EMA_SLOW = 9

    OR_START_HHMM = 915
    OR_END_HHMM = 930
    OR_BARS = 3
    ENTRY_CUTOFF_HHMM = 1130

    CAPITAL_FRACTION = 0.80

    FUT_EXPIRY = "current_month"
    EXPIRY = "current_week"
    LOT_SIZE = 65
    OPTION_STRIKE_COUNT = 15

    POINTS_TARGET = 20.0
    STOP_LOSS_PCT = -10.0

    # Share of lots sold when the target is hit; the rest runs to EMA/breakeven.
    PARTIAL_EXIT_PCT = 60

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
        self.day = None
        self.or_high = None
        self.or_low = None
        self.traded = False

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

    def _bar_clock(self, bar):

        dt = datetime.fromtimestamp(bar["open_ts"], _IST)

        return dt.strftime("%Y%m%d"), dt.hour * 100 + dt.minute

    def _roll_day(self, bar):

        day, _ = self._bar_clock(bar)

        if day != self.day:
            self.day = day
            self.or_high = None
            self.or_low = None
            self.traded = False

    def _update_range(self, ctx, bars):

        if self.or_high is not None:
            return

        highs = []
        lows = []

        for b in bars:

            day, hhmm = self._bar_clock(b)

            if (
                day == self.day and
                self.OR_START_HHMM <= hhmm < self.OR_END_HHMM
            ):
                highs.append(b["high"])
                lows.append(b["low"])

        if len(highs) < self.OR_BARS:
            return

        self.or_high = max(highs)
        self.or_low = min(lows)

        ctx.log(
            "opening range set : high=%.2f low=%.2f"
            % (self.or_high, self.or_low)
        )

    def on_start(self, ctx):

        self.fut = ctx.futures(self.FUT_EXPIRY)

        if not self.fut:
            ctx.log("No monthly future found")
            return

        ctx.subscribe(
            self.fut["symbol"],
            self.fut["exchange"]
        )

        # Seed history so the opening range is known after a mid-day start.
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

        if self._hard_exit(ctx):
            return

        if self._manage_open_position(ctx):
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

        self._on_bar_close(ctx)

    def _hard_exit(self, ctx):

        if ctx.now_ist()["hhmm"] < ctx.exit_hhmm:
            return False

        if ctx.position():

            ctx.log(
                "Configured hard exit - closing all positions"
            )

            self._exit_position(ctx)

            self._reset_state()

        return True

    def _manage_open_position(self, ctx):

        if not ctx.position():
            return False

        if self.phase == "FULL":

            if not self._monitor_due(ctx):
                return False

            return self._exit_stop_loss(ctx) or self._exit_points_target(ctx)

        if self.phase == "RUNNER":
            return self._exit_breakeven(ctx)

        return False

    def _on_bar_close(self, ctx):

        bars = ctx.closed_bars(
            self.fut["symbol"],
            self.fut["exchange"],
            self.INTERVAL
        )

        if not bars:
            return

        self._roll_day(bars[-1])
        self._update_range(ctx, bars)

        if ctx.position():
            self._ema_exit(ctx, bars)
            return

        self._try_entry(ctx, bars[-1])

    def _ema_exit(self, ctx, bars):

        if len(bars) < self.EMA_SLOW + 2:
            return

        closes = [b["close"] for b in bars]

        fast = ctx.ema(closes, self.EMA_FAST)
        slow = ctx.ema(closes, self.EMA_SLOW)

        if (
            fast[-1] is None or fast[-2] is None or
            slow[-1] is None or slow[-2] is None
        ):
            return

        f, f1 = fast[-1], fast[-2]
        s, s1 = slow[-1], slow[-2]

        ctx.log(
            "checking exit setup : side=%s EMA%d=%.2f EMA%d=%.2f"
            % (self.side, self.EMA_FAST, f, self.EMA_SLOW, s)
        )

        if self.side == "CE":
            crossed = f1 >= s1 and f < s
        elif self.side == "PE":
            crossed = f1 <= s1 and f > s
        else:
            return

        if not crossed:
            return

        ctx.log(
            "EXIT %s : EMA%d crossed EMA%d against the trade - placing sell order"
            % (self.side, self.EMA_FAST, self.EMA_SLOW)
        )

        self._exit_position(ctx)

        self._reset_state()

    def _try_entry(self, ctx, bar):

        if self.traded:
            return

        _, open_hhmm = self._bar_clock(bar)

        if open_hhmm < self.OR_END_HHMM:
            return

        close_min = (open_hhmm // 100) * 60 + open_hhmm % 100 + self.BAR_MINUTES
        cutoff_min = (self.ENTRY_CUTOFF_HHMM // 100) * 60 + self.ENTRY_CUTOFF_HHMM % 100

        if close_min > cutoff_min:
            return

        if self.or_high is None:

            ctx.log("opening range not available - no trade today")

            return

        o = bar["open"]
        c = bar["close"]

        ctx.log(
            "checking breakout : O=%.2f C=%.2f range high=%.2f low=%.2f"
            % (o, c, self.or_high, self.or_low)
        )

        if o <= self.or_high < c:

            ctx.log("decision : CE breakout above range high")

            self._enter(ctx, "CE")

        elif c < self.or_low <= o:

            ctx.log("decision : PE breakout below range low")

            self._enter(ctx, "PE")

        else:

            ctx.log("decision : no breakout")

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
        self.traded = True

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
