class Strategy:
    """NIFTY monthly futures + current-week (Tuesday) highest-OI option.

    Signals come from the monthly futures. Option strikes are taken from
    the current week's chain — NIFTY weekly expiry is every Tuesday.

    Entry:
      * 5-minute candle close crosses ABOVE EMA 9 -> buy highest-OI ITM CE
      * 5-minute candle close crosses BELOW EMA 9 -> buy highest-OI ITM PE

    Exit after the candle closes (EMA 5/9 crossover is NOT an exit):
      CE: bearish candle AND EMA5 crossed from above this candle's 50%
          to below it (previous EMA5 and current EMA5 vs this candle mid)
      PE: bullish candle AND EMA5 crossed from below this candle's 50%
          to above it

    Stop-loss (checked every tick, does not wait for bar close):
      * option premium is down 10% or more from entry -> flatten

    Session (IST):
      * no new entries before 09:30 or after 14:30
      * flatten every open order/position at 15:00
      * signal exits still run between 14:30 and 15:00

    Size: 80% of available cash / (premium x lotsize), whole lots only.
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
        ctx.subscribe(self.fut["symbol"], self.fut["exchange"])
        bars = ctx.candles(
            self.fut["symbol"], self.fut["exchange"], self.INTERVAL, days=5,
        )
        ctx.log("watching %s (%d history bars)" % (self.fut["symbol"], len(bars)))
        ctx.log(
            "options: current week Tuesday expiry (rank=%s)"
            % self.EXPIRY
        )
        ctx.log("available cash Rs %.2f (will use %.0f%%)" % (
            ctx.available_cash(), self.CAPITAL_FRACTION * 100,
        ))
        ctx.log(
            "session IST: entries 09:30-14:30, square-off 15:00, "
            "stop-loss %.0f%%" % self.STOP_LOSS_PCT
        )

    def on_tick(self, ctx, tick):
        now = ctx.now_ist()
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
            self.fut["symbol"], self.fut["exchange"], self.INTERVAL,
        )
        if len(bars) < self.EMA_SLOW + 2:
            return
        closes = [b["close"] for b in bars]
        ema5 = ctx.ema(closes, self.EMA_FAST)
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
        e5, e51 = ema5[-1], ema5[-2]
        e9, e91 = ema9[-1], ema9[-2]

        # 50% of THIS closed candle (high to low). Both EMA samples are
        # compared to this same level so a range change on the last bar
        # cannot fake a cross.
        candle_mid = (h + l) / 2.0

        ctx.log(
            "close=%.2f EMA5=%.2f EMA9=%.2f "
            "open=%.2f high=%.2f low=%.2f 50%%=%.2f"
            % (c, e5, e9, o, h, l, candle_mid)
        )

        if ctx.position():
            if self.side == "CE":
                bearish_candle = c < o
                ema5_crossed_below_50 = e51 >= candle_mid and e5 < candle_mid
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
                ema5_crossed_above_50 = e51 <= candle_mid and e5 > candle_mid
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

        hhmm = now["hhmm"]
        if hhmm < self.ENTRY_START_HHMM or hhmm > self.ENTRY_CUTOFF_HHMM:
            return

        if c1 <= e91 and c > e9:
            self._enter(ctx, "CE")
        elif c1 >= e91 and c < e9:
            self._enter(ctx, "PE")

    def _enter(self, ctx, option_type):
        hhmm = ctx.now_ist()["hhmm"]
        if hhmm < self.ENTRY_START_HHMM or hhmm > self.ENTRY_CUTOFF_HHMM:
            return
        pick = ctx.highest_oi(option_type, expiry=self.EXPIRY)
        if not pick:
            ctx.log("no OI strike for " + option_type)
            return
        premium = pick.get("ltp") or ctx.ltp(pick["symbol"], pick["exchange"]) or 0
        sized = ctx.size_lots(premium, pick["lotsize"] or 1, self.CAPITAL_FRACTION)
        if sized["lots"] < 1:
            ctx.log(
                "skip %s: 80%% budget Rs %.2f cannot buy 1 lot at Rs %.2f "
                "(premium %.2f x lot %s)"
                % (
                    option_type, sized["budget"], sized["cost_per_lot"],
                    premium, sized["lotsize"],
                )
            )
            return
        ctx.buy(pick["symbol"], pick["exchange"], sized["qty"])
        ctx.subscribe(pick["symbol"], pick["exchange"])
        self.side = option_type
        self.opt = pick
        self.entry_px = premium
        ctx.log(
            "ENTRY %s %s | symbol=%s | expiry=%s | strike=%s | spot=%s | "
            "ATM=%s | OI=%s | lots=%s | qty=%s | cash=%.2f | budget=%.2f"
            % (
                option_type, pick.get("moneyness") or "ITM",
                pick["symbol"], pick.get("expiry"), pick.get("strike"),
                pick.get("spot"), pick.get("atm_strike"), pick["oi"],
                sized["lots"], sized["qty"], sized["available"], sized["budget"],
            )
        )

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
        return ctx.ltp(opt["symbol"], opt["exchange"])

    def _exit_stop_loss(self, ctx, tick):
        opt = self.opt
        if not opt:
            return False
        entry = ctx.avg_price(opt["symbol"], opt["exchange"]) or self.entry_px
        if not entry or entry <= 0:
            return False
        ltp = self._option_ltp(ctx, tick)
        if not ltp or ltp <= 0:
            return False
        pnl_pct = (float(ltp) - float(entry)) / float(entry) * 100.0
        if pnl_pct > self.STOP_LOSS_PCT:
            return False
        ctx.log(
            "EXIT %s: stop-loss %.2f%% (limit %.0f%%) entry=%.2f ltp=%.2f"
            % (self.side or "OPT", pnl_pct, self.STOP_LOSS_PCT, entry, ltp)
        )
        ctx.flatten()
        self.side = None
        self.opt = None
        self.entry_px = None
        return True

    def on_stop(self, ctx):
        ctx.log("Strategy stopped - flattening position")
        ctx.flatten()
        self.side = None
        self.opt = None
        self.entry_px = None
