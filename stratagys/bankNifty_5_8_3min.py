"""BankNifty monthly futures, nearest ITM option. Upstox.

Run this with underlying BANKNIFTY and the Upstox broker. Contracts come
from the master contract (do not build symbols by hand):

  Future  BANKNIFTY29OCT26FUT
  Option  BANKNIFTY26OCT2954000CE

Entry, only after the 3-minute candle closes, and only from 09:30 to 15:15 IST:
  * EMA 5 crosses above EMA 8 -> buy the nearest ITM CE
  * EMA 5 crosses below EMA 8 -> buy the nearest ITM PE

Exit after the 3-minute candle closes:
  * CE: EMA 5 crosses back below EMA 8
  * PE: EMA 5 crosses back above EMA 8

Hard exit: flatten everything at 15:15 IST. No new trades before 09:30
or at/after 15:15.

Size: 80% of available cash. BankNifty lot size is 30 shares. If the
position is more than 45 lots, it is sent as several orders of at most
45 lots each.

Orders are MARKET. Upstox places F&O market orders with market price
protection (MPP). Indicators are TA-Lib via ctx (do not import talib).
"""


class Strategy:
    INTERVAL = "3m"
    EMA_FAST = 5
    EMA_SLOW = 8
    CAPITAL_FRACTION = 0.8
    TRADE_START_HHMM = 930
    HARD_EXIT_HHMM = 1515
    EXPIRY = "current_month"
    LOT_SIZE = 30
    MAX_LOTS_PER_ORDER = 45
    UNDERLYING = "BANKNIFTY"
    BROKER = "upstox"

    def __init__(self):
        self.fut = None
        self.side = None
        self.opt = None

    def on_start(self, ctx):
        underlying = (ctx.underlying or "").upper()
        if underlying != self.UNDERLYING:
            ctx.log("set the strategy underlying to BANKNIFTY (got %s)" % (ctx.underlying or ""))
            return
        broker = (getattr(ctx, "broker", None) or "").lower()
        if broker and broker != self.BROKER:
            ctx.log("this strategy trades on Upstox (broker is %s)" % broker)
            return

        self.fut = ctx.futures(self.EXPIRY)
        if not self.fut:
            ctx.log("no monthly futures for " + ctx.underlying)
            return
        ctx.subscribe(self.fut["symbol"], self.fut["exchange"])
        bars = ctx.candles(
            self.fut["symbol"], self.fut["exchange"], self.INTERVAL, days=5,
        )
        ctx.log("watching %s (%d history bars)" % (self.fut["symbol"], len(bars)))
        ctx.log(
            "available cash Rs %.2f (will use %.0f%%, max %d lots per order)"
            % (ctx.available_cash(), self.CAPITAL_FRACTION * 100, self.MAX_LOTS_PER_ORDER)
        )

    def on_tick(self, ctx, tick):
        if not self.fut:
            return
        if tick.get("symbol") != self.fut["symbol"]:
            return

        now = ctx.now_ist()
        hhmm = now["hhmm"]
        if hhmm >= self.HARD_EXIT_HHMM:
            if ctx.position() or self.side:
                self._square(
                    ctx,
                    "HARD EXIT at %s IST - square off all open positions" % now["time"],
                )
            return

        closed = ctx.on_bar(tick, self.INTERVAL)
        if not closed:
            return
        if hhmm < self.TRADE_START_HHMM:
            return

        bars = ctx.closed_bars(
            self.fut["symbol"], self.fut["exchange"], self.INTERVAL,
        )
        if len(bars) < self.EMA_SLOW + 2:
            return
        closes = [b["close"] for b in bars]
        ema5 = ctx.ema(closes, self.EMA_FAST)
        ema8 = ctx.ema(closes, self.EMA_SLOW)
        if len(ema5) < 2 or len(ema8) < 2:
            return
        if ema5[-1] is None or ema5[-2] is None:
            return
        if ema8[-1] is None or ema8[-2] is None:
            return

        candle = bars[-1]
        e5, e51 = ema5[-1], ema5[-2]
        e8, e81 = ema8[-1], ema8[-2]
        crossed_up = e51 <= e81 and e5 > e8
        crossed_down = e51 >= e81 and e5 < e8

        ctx.log(
            "close=%.2f EMA5=%.2f EMA8=%.2f cross_up=%s cross_down=%s"
            % (candle["close"], e5, e8, crossed_up, crossed_down)
        )

        if self.side == "CE":
            if crossed_down:
                self._square(
                    ctx,
                    "EXIT CE: EMA5 crossed below EMA8 after the 3m close "
                    "(EMA5 %.2f -> %.2f, EMA8 %.2f -> %.2f)" % (e51, e5, e81, e8),
                )
            return

        if self.side == "PE":
            if crossed_up:
                self._square(
                    ctx,
                    "EXIT PE: EMA5 crossed above EMA8 after the 3m close "
                    "(EMA5 %.2f -> %.2f, EMA8 %.2f -> %.2f)" % (e51, e5, e81, e8),
                )
            return

        if ctx.position():
            ctx.log("open position has no tracked side; holding for the 15:15 exit")
            return

        if crossed_up:
            self._enter(ctx, "CE")
        elif crossed_down:
            self._enter(ctx, "PE")

    def _enter(self, ctx, option_type):
        pick = ctx.nearest_itm(option_type, expiry=self.EXPIRY)
        if not pick:
            ctx.log("no ITM strike for " + option_type)
            return
        premium = pick.get("ltp") or ctx.ltp(pick["symbol"], pick["exchange"]) or 0
        lotsize = int(pick.get("lotsize") or self.LOT_SIZE)
        sized = ctx.size_lots(premium, lotsize, self.CAPITAL_FRACTION)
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

        orders = self._send_slices(
            ctx, "BUY", pick["symbol"], pick["exchange"], sized["qty"], lotsize,
        )
        ctx.subscribe(pick["symbol"], pick["exchange"])
        self.side = option_type
        self.opt = pick
        ctx.log(
            "ENTRY %s ITM | symbol=%s | strike=%s | spot=%s | ATM=%s | "
            "lots=%s | qty=%s | orders=%s | cash=%.2f | budget=%.2f"
            % (
                option_type,
                pick["symbol"], pick.get("strike"),
                pick.get("spot"), pick.get("atm_strike"),
                sized["lots"], sized["qty"], orders,
                sized["available"], sized["budget"],
            )
        )

    def _square(self, ctx, reason):
        ctx.log(reason)
        if not self.opt:
            if ctx.position():
                ctx.flatten()
            self.side = None
            self.opt = None
            return
        symbol = self.opt["symbol"]
        exchange = self.opt["exchange"]
        qty = int(ctx.position(symbol, exchange) or 0)
        lotsize = int(self.opt.get("lotsize") or self.LOT_SIZE)
        if qty > 0:
            self._send_slices(ctx, "SELL", symbol, exchange, qty, lotsize)
        elif ctx.position():
            ctx.flatten()
        self.side = None
        self.opt = None

    def _send_slices(self, ctx, action, symbol, exchange, qty, lotsize):
        """Send ``qty`` shares as MARKET orders of at most 45 lots each."""
        lotsize = max(1, int(lotsize or self.LOT_SIZE))
        max_qty = self.MAX_LOTS_PER_ORDER * lotsize
        left = int(qty)
        n = 0
        while left > 0:
            chunk = min(max_qty, left)
            n += 1
            if action == "BUY":
                ctx.buy(symbol, exchange, chunk)
            else:
                ctx.sell(symbol, exchange, chunk)
            ctx.log(
                "MPP %s order %d | %s | qty=%d | lots=%d (max %d)"
                % (action, n, symbol, chunk, chunk // lotsize, self.MAX_LOTS_PER_ORDER)
            )
            left -= chunk
        return n

    def on_stop(self, ctx):
        ctx.log("Strategy stopped - flattening position")
        ctx.flatten()
        self.side = None
        self.opt = None
