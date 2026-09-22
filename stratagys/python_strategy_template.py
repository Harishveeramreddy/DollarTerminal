"""OpenBull Python strategy template (TA-Lib indicators).

Paste this into the strategy wizard, or upload the file. Runtime uses the
saved ``source_code`` in the database (live, sandbox, and backtest).

Do not ``import talib``. Indicators run through ``ctx``:

    ctx.ema(closes, 9)
    ctx.sma(closes, 20)
    ctx.rsi(closes, 14)
    ctx.atr(bars, 14)
    ctx.macd(closes)                 # macd, signal, hist
    ctx.bbands(closes, 20)           # upper, mid, lower
    ctx.vwap(bars)                   # session VWAP (not in TA-Lib)
    ctx.talib.ADX(bars, timeperiod=14)
    ctx.indicator("STOCH", bars)

Whatever you call is overlaid on the live futures chart (price pane for
EMA/SMA/BBANDS/VWAP, lower pane for RSI/MACD/ATR/…).
"""


class Strategy:
    """NIFTY monthly futures + highest-OI option.

    Entry:
      * 5-minute candle close crosses ABOVE EMA 9 -> buy highest-OI ITM CE
      * 5-minute candle close crosses BELOW EMA 9 -> buy highest-OI ITM PE

    Hard exit:
      * flatten everything at 15:15 IST
      * do not carry positions forward

    Exit after the candle closes (EMA 5/9 crossover is NOT an exit):
      CE: bearish candle AND EMA5 crossed from above this candle's 50%
          to below it (previous EMA5 and current EMA5 vs this candle mid)
      PE: bullish candle AND EMA5 crossed from below this candle's 50%
          to above it

    Size: 80% of available cash / (premium x lotsize), whole lots only.
    """

    INTERVAL = "5m"
    EMA_FAST = 5
    EMA_SLOW = 9
    CAPITAL_FRACTION = 0.8
    HARD_EXIT_HHMM = 1515
    EXPIRY = "current_month"

    def __init__(self):
        self.fut = None
        self.side = None
        self.opt = None

    def on_start(self, ctx):
        self.fut = ctx.futures(self.EXPIRY)
        if not self.fut:
            ctx.log("no monthly futures for " + ctx.underlying)
            return
        ctx.subscribe(self.fut["symbol"], self.fut["exchange"])
        bars = ctx.candles(
            self.fut["symbol"], self.fut["exchange"], self.INTERVAL, days=5,
        )
        ctx.log("watching %s (%d history bars)" % (self.fut["symbol"], len(bars)))
        ctx.log("available cash Rs %.2f (will use %.0f%%)" % (
            ctx.available_cash(), self.CAPITAL_FRACTION * 100,
        ))

    def on_tick(self, ctx, tick):
        if not self.fut:
            return
        if tick.get("symbol") != self.fut["symbol"]:
            return
        now = ctx.now_ist()
        if now["hhmm"] >= self.HARD_EXIT_HHMM:
            if ctx.position():
                ctx.log(
                    "HARD EXIT at %s IST - square off all open positions"
                    % now["time"]
                )
                ctx.flatten()
                self.side = None
                self.opt = None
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
        # rsi14 = ctx.rsi(closes, 14)
        # atr14 = ctx.atr(bars, 14)
        # macd, signal, hist = ctx.macd(closes)
        # adx14 = ctx.talib.ADX(bars, timeperiod=14)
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
                return

        if c1 <= e91 and c > e9:
            self._enter(ctx, "CE")
        elif c1 >= e91 and c < e9:
            self._enter(ctx, "PE")

    def _enter(self, ctx, option_type):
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
        ctx.log(
            "ENTRY %s %s | symbol=%s | strike=%s | spot=%s | ATM=%s | "
            "OI=%s | lots=%s | qty=%s | cash=%.2f | budget=%.2f"
            % (
                option_type, pick.get("moneyness") or "ITM",
                pick["symbol"], pick.get("strike"),
                pick.get("spot"), pick.get("atm_strike"), pick["oi"],
                sized["lots"], sized["qty"], sized["available"], sized["budget"],
            )
        )

    def on_stop(self, ctx):
        ctx.log("Strategy stopped - flattening position")
        ctx.flatten()
        self.side = None
        self.opt = None
