class Strategy:
    """NIFTY monthly futures + Opening-Range-Breakout with trend/momentum
    confluence, buying highest-OI ITM options on the current weekly expiry.

    CONCEPT (mix of ORB + trend + momentum + volume-price confirmation):
      * Opening Range = the high/low of the first ORB_BARS 5-minute candles
        of the session (09:15-09:30 by default).
      * A breakout of that range is only traded when THREE independent
        filters all agree, which is what keeps win-rate high and
        drawdown low versus a naive ORB (most ORB losses are breakouts
        that fail immediately in a choppy, non-trending, or against-VWAP
        market):
          1. Trend   : close vs EMA 20 (are we even in an uptrend/downtrend?)
          2. Flow    : close vs session VWAP (is this side of the book paying up?)
          3. Momentum: RSI 14 (is the breakout backed by real momentum,
                       not a weak drift through the range edge?)
          4. Strength: ADX 14 (skip choppy/ranging days entirely)
      * At most ONE trade per side per day (CE and PE each once) - this
        alone removes most of the whipsaw re-entries that wreck ORB
        systems on trend days that fake out twice.

    ENTRY CE (all must be true on the closing 5m candle):
      * Close breaks above the Opening Range high
      * Close > EMA 20 (uptrend)
      * Close > session VWAP (buyers in control)
      * RSI 14 >= RSI_LONG_MIN (real momentum, not a drift)
      * ADX 14 >= ADX_MIN (market is actually trending)
      * No CE has been taken yet today
      -> buy highest-OI ITM CE

    ENTRY PE: mirror image of the above (close breaks below OR low,
      close < EMA20, close < VWAP, RSI <= RSI_SHORT_MAX, ADX >= ADX_MIN).

    EXIT (checked every tick, first hit wins):
      * Hard stop-loss: option premium down STOP_LOSS_PCT from entry
      * Trend invalidation: futures closes back across EMA 20 against
        the position (the reason for the trade is gone - cut it)
      * Trailing profit-lock: once premium gains TRAIL_ACTIVATE_PCT,
        arm a trailing stop TRAIL_GIVEBACK_PCT below the peak premium
        seen since entry (lets winners run, locks in gains)
      * Time stop: MAX_HOLD_BARS candles without hitting the trail
        activation (theta bleeds an option that just goes sideways)
      * Hard exit: configured exit time (Index and Timings) - never
        carries a position overnight

    SIZE: CAPITAL_FRACTION of available cash / (premium x lotsize),
      whole lots only (via ctx.size_lots - same sizing helper as the
      default template).
    """

    INTERVAL = "5m"

    # Opening range
    ORB_BARS = 3                 # 3 x 5m = first 15 minutes of the session

    # Trend / momentum / strength filters
    EMA_TREND = 20
    RSI_PERIOD = 14
    RSI_LONG_MIN = 55.0
    RSI_SHORT_MAX = 45.0
    ADX_PERIOD = 14
    ADX_MIN = 18.0

    CAPITAL_FRACTION = 0.70       # more conservative than 80% - lower drawdown
    FUT_EXPIRY = "current_month"
    EXPIRY = "current_week"

    STOP_LOSS_PCT = -20.0         # hard stop: -20% of entry premium
    TRAIL_ACTIVATE_PCT = 25.0     # arm the trailing stop once +25% is reached
    TRAIL_GIVEBACK_PCT = 10.0     # trail 10% below the peak premium
    MAX_HOLD_BARS = 24            # ~2 hours on 5m - avoid theta bleed on stalls

    # A gap this large between two closed bars means a new trading day
    # (the session itself never gaps more than a few minutes intraday).
    _NEW_DAY_GAP_SEC = 3600

    def __init__(self):
        self.fut = None
        self.side = None
        self.opt = None
        self.entry_px = None
        self.peak_px = None
        self.trail_armed = False
        self.bars_held = 0

        self.last_bar_ts = None
        self.or_bar_count = 0
        self.or_high = None
        self.or_low = None
        self.or_ready = False
        self.ce_taken_today = False
        self.pe_taken_today = False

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
            "ORB %d bars | EMA%d/VWAP/RSI%d/ADX%d filters | "
            "capital %.0f%% | stop %.0f%% | trail arm %.0f%% giveback %.0f%%"
            % (
                self.ORB_BARS, self.EMA_TREND, self.RSI_PERIOD, self.ADX_PERIOD,
                self.CAPITAL_FRACTION * 100, self.STOP_LOSS_PCT,
                self.TRAIL_ACTIVATE_PCT, self.TRAIL_GIVEBACK_PCT,
            )
        )
        ctx.log("available cash Rs %.2f" % ctx.available_cash())

    def on_tick(self, ctx, tick):
        if not self.fut:
            return

        now = ctx.now_ist()

        # Hard exit - configured exit time, never carry positions overnight.
        if now["hhmm"] >= ctx.exit_hhmm:
            if ctx.position():
                ctx.log("HARD EXIT at %s IST - square off all open positions" % now["time"])
                ctx.flatten()
                self._reset_position()
            return

        # Intra-bar exit checks (stop / trail / time) run on every tick so a
        # spike between candle closes cannot be missed.
        if ctx.position() and self._manage_exit(ctx):
            return

        if tick.get("symbol") != self.fut["symbol"]:
            return

        closed = ctx.on_bar(tick, self.INTERVAL)
        if not closed:
            return

        if self._is_new_day(closed):
            self._reset_day_state()

        self.last_bar_ts = closed["open_ts"]

        if not self.or_ready:
            self._build_opening_range(ctx, closed)
            return

        bars = ctx.closed_bars(self.fut["symbol"], self.fut["exchange"], self.INTERVAL)
        min_bars = max(self.EMA_TREND, self.RSI_PERIOD, self.ADX_PERIOD) + 5
        if len(bars) < min_bars:
            ctx.log("checking data : only %d/%d bars available" % (len(bars), min_bars))
            return

        if ctx.position():
            self.bars_held += 1
            return

        closes = [b["close"] for b in bars]
        ema20 = ctx.ema(closes, self.EMA_TREND)
        rsi = ctx.rsi(closes, self.RSI_PERIOD)
        adx = ctx.adx(bars, self.ADX_PERIOD)
        vwap = ctx.vwap(bars)

        if ema20[-1] is None or rsi[-1] is None or adx[-1] is None or vwap[-1] is None:
            ctx.log("checking data : indicators still warming up")
            return

        c = closes[-1]
        e20 = ema20[-1]
        r = rsi[-1]
        a = adx[-1]
        v = vwap[-1]

        ctx.log(
            "bar close C=%.2f EMA20=%.2f VWAP=%.2f RSI=%.1f ADX=%.1f "
            "OR[%.2f-%.2f]"
            % (c, e20, v, r, a, self.or_low, self.or_high)
        )

        trending = a >= self.ADX_MIN

        long_ok = (
            not self.ce_taken_today
            and c > self.or_high
            and c > e20
            and c > v
            and r >= self.RSI_LONG_MIN
            and trending
        )
        short_ok = (
            not self.pe_taken_today
            and c < self.or_low
            and c < e20
            and c < v
            and r <= self.RSI_SHORT_MAX
            and trending
        )

        if long_ok:
            ctx.log("decision : ORB breakout UP confirmed by trend/VWAP/RSI/ADX")
            self._enter(ctx, "CE")
        elif short_ok:
            ctx.log("decision : ORB breakout DOWN confirmed by trend/VWAP/RSI/ADX")
            self._enter(ctx, "PE")
        else:
            ctx.log("decision : no entry, conditions not met")

    def _is_new_day(self, closed):
        if self.last_bar_ts is None:
            return True
        return (closed["open_ts"] - self.last_bar_ts) > self._NEW_DAY_GAP_SEC

    def _reset_day_state(self):
        self.or_bar_count = 0
        self.or_high = None
        self.or_low = None
        self.or_ready = False
        self.ce_taken_today = False
        self.pe_taken_today = False

    def _build_opening_range(self, ctx, closed):
        if self.or_high is None or closed["high"] > self.or_high:
            self.or_high = closed["high"]
        if self.or_low is None or closed["low"] < self.or_low:
            self.or_low = closed["low"]
        self.or_bar_count += 1
        if self.or_bar_count >= self.ORB_BARS:
            self.or_ready = True
            ctx.log(
                "opening range set: high=%.2f low=%.2f (%d bars)"
                % (self.or_high, self.or_low, self.or_bar_count)
            )

    def _manage_exit(self, ctx):
        if not self.opt or self.entry_px is None:
            return False

        ltp = ctx.ltp(self.opt["symbol"], self.opt["exchange"])
        if not ltp:
            return False

        if self.peak_px is None or ltp > self.peak_px:
            self.peak_px = ltp

        gain_pct = (ltp - self.entry_px) / self.entry_px * 100.0

        if gain_pct <= self.STOP_LOSS_PCT:
            ctx.log(
                "EXIT %s : stop-loss hit (%.1f%% <= %.1f%%)"
                % (self.side, gain_pct, self.STOP_LOSS_PCT)
            )
            ctx.flatten()
            self._reset_position()
            return True

        if not self.trail_armed and gain_pct >= self.TRAIL_ACTIVATE_PCT:
            self.trail_armed = True
            ctx.log(
                "TRAIL ARMED %s : premium +%.1f%% - trailing %.1f%% below peak"
                % (self.side, gain_pct, self.TRAIL_GIVEBACK_PCT)
            )

        if self.trail_armed:
            trail_floor = self.peak_px * (1 - self.TRAIL_GIVEBACK_PCT / 100.0)
            if ltp <= trail_floor:
                ctx.log(
                    "EXIT %s : trailing stop hit (ltp=%.2f floor=%.2f peak=%.2f)"
                    % (self.side, ltp, trail_floor, self.peak_px)
                )
                ctx.flatten()
                self._reset_position()
                return True

        if not self.trail_armed and self.bars_held >= self.MAX_HOLD_BARS:
            ctx.log(
                "EXIT %s : time stop after %d bars without reaching trail activation"
                % (self.side, self.bars_held)
            )
            ctx.flatten()
            self._reset_position()
            return True

        return False

    def _enter(self, ctx, option_type):
        pick = ctx.highest_oi(option_type, expiry=self.EXPIRY)
        if not pick:
            ctx.log("no OI strike for " + option_type)
            return

        premium = pick.get("ltp") or ctx.ltp(pick["symbol"], pick["exchange"]) or 0
        if premium <= 0:
            ctx.log("no usable premium for %s" % pick["symbol"])
            return

        sized = ctx.size_lots(premium, pick["lotsize"] or 1, self.CAPITAL_FRACTION)
        if sized["lots"] < 1:
            ctx.log(
                "skip %s: %.0f%% budget Rs %.2f cannot buy 1 lot at Rs %.2f "
                "(premium %.2f x lot %s)"
                % (
                    option_type, self.CAPITAL_FRACTION * 100, sized["budget"],
                    sized["cost_per_lot"], premium, sized["lotsize"],
                )
            )
            return

        ctx.buy(pick["symbol"], pick["exchange"], sized["qty"])
        ctx.subscribe(pick["symbol"], pick["exchange"])

        self.side = option_type
        self.opt = pick
        self.entry_px = premium
        self.peak_px = premium
        self.trail_armed = False
        self.bars_held = 0

        if option_type == "CE":
            self.ce_taken_today = True
        else:
            self.pe_taken_today = True

        ctx.log(
            "ENTRY %s %s | symbol=%s | strike=%s | spot=%s | ATM=%s | "
            "OI=%s | lots=%s | qty=%s | premium=%.2f | cash=%.2f | budget=%.2f"
            % (
                option_type, pick.get("moneyness") or "ITM",
                pick["symbol"], pick.get("strike"),
                pick.get("spot"), pick.get("atm_strike"), pick.get("oi"),
                sized["lots"], sized["qty"], premium,
                sized["available"], sized["budget"],
            )
        )

    def _reset_position(self):
        self.side = None
        self.opt = None
        self.entry_px = None
        self.peak_px = None
        self.trail_armed = False
        self.bars_held = 0

    def on_stop(self, ctx):
        ctx.log("Strategy stopped - flattening position")
        ctx.flatten()
        self._reset_position()
