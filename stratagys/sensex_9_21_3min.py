"""SENSEX 3-minute EMA 9/21 crossover -> current-week ITM option buying.

Create the strategy with underlying SENSEX on BSE_INDEX; options trade on BFO.
Signals come from the SENSEX index chart (futures proxy in backtest).
Stop loss and 1R/2R/3R targets are tracked on index price; orders are on the
current-week ITM CE (bullish) or PE (bearish).

Runtime constants below must stay plain literals (read by the platform).
"""

import datetime
import time


class Strategy:
    INTERVAL = "3m"
    EMA_FAST = 9
    EMA_SLOW = 21
    EXPIRY = "current_week"

    ENTRY_START_HHMM = 915
    ENTRY_CUTOFF_HHMM = 1500
    SQUARE_OFF_HHMM = 1515

    CAPITAL_FRACTION = 0.8
    PRICE_BUFFER = 1.02
    MAX_LOTS_PER_ORDER = 20
    ORDER_GAP_SEC = 1.0
    EXIT_MAX_RETRIES = 5
    SWING_LEFT = 2
    SWING_RIGHT = 2
    SETUP_MAX_BARS = 10
    HISTORY_DAYS = 5

    def __init__(self):
        self.sig = None
        self.setup = None
        self.trade = None
        self.halted = False

    # ------------------------------------------------------------------ hooks

    def on_start(self, ctx):
        if getattr(ctx, "mode", "") == "backtest":
            fut = ctx.futures("current_month")
            if not fut:
                ctx.log("no monthly futures for " + ctx.underlying)
                return
            self.sig = (fut["symbol"].upper(), fut["exchange"].upper())
        else:
            self.sig = (ctx.underlying.upper(), ctx.underlying_exchange.upper())
        bars = ctx.candles(self.sig[0], self.sig[1], self.INTERVAL, days=self.HISTORY_DAYS)
        ctx.log("watching %s (%d history bars)" % (self.sig[0], len(bars)))
        ctx.log("available cash Rs %.2f" % ctx.available_cash())

    def on_tick(self, ctx, tick):
        if not self.sig:
            return
        if str(tick.get("symbol") or "").upper() != self.sig[0]:
            return
        try:
            ltp = float(tick.get("ltp"))
        except (TypeError, ValueError):
            return
        if ltp <= 0:
            return
        hhmm = ctx.now_ist()["hhmm"]

        if self.trade is not None:
            self._sync(ctx)
        if self.trade is not None:
            if hhmm >= self.SQUARE_OFF_HHMM:
                self._exit(ctx, "EXIT reason=End Of Day Square-Off at %d IST" % hhmm)
            elif not self.trade["exiting"]:
                self._manage_tick(ctx, ltp)
            if self.trade is not None:
                self._pump(ctx)
        if hhmm >= self.SQUARE_OFF_HHMM:
            self.setup = None

        if ctx.on_bar(tick, self.INTERVAL):
            self._on_bar_close(ctx, ltp, hhmm)
            if self.trade is not None:
                self._pump(ctx)

    def on_stop(self, ctx):
        ctx.log("Strategy stopped - flattening position")
        ctx.flatten()
        self.setup = None
        self.trade = None

    # ------------------------------------------------------------- bar logic

    def _on_bar_close(self, ctx, ltp, hhmm):
        bars = ctx.closed_bars(self.sig[0], self.sig[1], self.INTERVAL)
        if len(bars) < self.EMA_SLOW + 2:
            return
        closes = [b["close"] for b in bars]
        ema_f = ctx.ema(closes, self.EMA_FAST)
        ema_s = ctx.ema(closes, self.EMA_SLOW)
        f0, f1, s0, s1 = ema_f[-1], ema_f[-2], ema_s[-1], ema_s[-2]
        if f0 is None or f1 is None or s0 is None or s1 is None:
            return

        bar = bars[-1]
        ctx.log(
            "bar close %.2f EMA%d=%.2f EMA%d=%.2f high=%.2f low=%.2f"
            % (bar["close"], self.EMA_FAST, f0, self.EMA_SLOW, s0, bar["high"], bar["low"])
        )
        bull_x = f1 <= s1 and f0 > s0
        bear_x = f1 >= s1 and f0 < s0

        t = self.trade
        if t is not None:
            opposite = (t["dir"] == 1 and bear_x) or (t["dir"] == -1 and bull_x)
            if not opposite:
                if t["stage"] >= 3 and not t["exiting"]:
                    self._trail(ctx, bars, ltp)
                return
            self._exit(ctx, "EXIT reason=Opposite EMA Cross (EMA%d x EMA%d)" % (self.EMA_FAST, self.EMA_SLOW))

        if hhmm >= self.ENTRY_CUTOFF_HHMM:
            if self.setup is not None:
                ctx.log("skip: setup cancelled, past entry cutoff %d" % self.ENTRY_CUTOFF_HHMM)
            self.setup = None
            return

        if bull_x or bear_x:
            if self.setup is not None:
                ctx.log("setup discarded, fresh crossover replaces it")
            self.setup = {
                "side": "CE" if bull_x else "PE",
                "high": bar["high"],
                "low": bar["low"],
                "ts": bar["open_ts"],
                "bars": 0,
                "pullback": False,
            }
            ctx.log(
                "%s crossover at %s IST | candle high=%.2f low=%.2f - setup active"
                % (self.setup["side"], self._hm(bar["open_ts"]), bar["high"], bar["low"])
            )
            return

        s = self.setup
        if s is None:
            return
        bull = s["side"] == "CE"
        if (bull and f0 <= s0) or (not bull and f0 >= s0):
            ctx.log("skip: setup cancelled, EMAs no longer aligned")
            self.setup = None
            return
        s["bars"] += 1
        if s["bars"] > self.SETUP_MAX_BARS:
            ctx.log("skip: setup expired after %d candles" % self.SETUP_MAX_BARS)
            self.setup = None
            return

        c = bar["close"]
        prior = bars[:-1]
        trigger = s["high"] if bull else s["low"]
        level = self._last_pivot(prior, "high" if bull else "low")
        if bull:
            by_pullback = s["pullback"] and c > trigger
            by_swing = level is not None and c > level
        else:
            by_pullback = s["pullback"] and c < trigger
            by_swing = level is not None and c < level

        if by_pullback or by_swing:
            self.setup = None
            self._enter(ctx, s, bars, ltp, hhmm, by_pullback, by_swing, level)
            return

        self._track_pullback(ctx, s, bars, s0, trigger, level)

    # -------------------------------------------------------------- pullback

    def _pullback_kind(self, bar, prev, trigger, bull):
        c = bar["close"]
        inside = bar["high"] <= prev["high"] and bar["low"] >= prev["low"]
        if bull:
            if c <= prev["close"]:
                return "flat/lower close"
            if c < bar["open"]:
                return "bearish candle"
            if inside:
                return "inside bar (pause)"
            if c <= trigger:
                return "stalled below crossover high"
            return None
        if c >= prev["close"]:
            return "flat/higher close"
        if c > bar["open"]:
            return "bullish candle"
        if inside:
            return "inside bar (pause)"
        if c >= trigger:
            return "stalled above crossover low"
        return None

    def _track_pullback(self, ctx, s, bars, ema_slow, trigger, level):
        bull = s["side"] == "CE"
        bar = bars[-1]
        c = bar["close"]
        tail = "Pullback Trigger Level=%.2f (crossover %s) | swing level=%s" % (
            trigger, "high" if bull else "low", self._f(level),
        )
        if s["pullback"]:
            ctx.log("Pullback armed, waiting: close=%.2f | %s" % (c, tail))
            return
        if (bull and c <= ema_slow) or (not bull and c >= ema_slow):
            ctx.log(
                "Pullback Rejected: close %.2f lost EMA%d %.2f, trend not aligned | %s"
                % (c, self.EMA_SLOW, ema_slow, tail)
            )
            return
        kind = self._pullback_kind(bar, bars[-2], trigger, bull)
        if kind is None:
            ctx.log("Pullback Rejected: no retracement, price still extending | %s" % tail)
            return
        s["pullback"] = True
        ctx.log("Pullback Detected (%s): close=%.2f | %s" % (kind, c, tail))

    def _hm(self, ts):
        ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        return datetime.datetime.fromtimestamp(ts, ist).strftime("%H:%M")

    def _f(self, v):
        return "n/a" if v is None else "%.2f" % v

    # ----------------------------------------------------------------- swings

    def _is_pivot(self, bars, i, kind):
        left_n, right_n = self.SWING_LEFT, self.SWING_RIGHT
        if i - left_n < 0 or i + right_n >= len(bars):
            return False
        v = bars[i][kind]
        left = [bars[j][kind] for j in range(i - left_n, i)]
        right = [bars[j][kind] for j in range(i + 1, i + right_n + 1)]
        if kind == "high":
            return v > max(left) and v >= max(right)
        return v < min(left) and v <= min(right)

    def _last_pivot(self, bars, kind):
        for i in range(len(bars) - 1 - self.SWING_RIGHT, self.SWING_LEFT - 1, -1):
            if self._is_pivot(bars, i, kind):
                return bars[i][kind]
        return None

    # ------------------------------------------------------------------ entry

    def _enter(self, ctx, s, bars, ltp, hhmm, by_pullback, by_swing, level):
        if self.halted:
            ctx.log("skip %s: strategy halted, an earlier exit failed" % s["side"])
            return
        if self.trade is not None:
            ctx.log("skip %s: previous position is still closing" % s["side"])
            return
        if hhmm < self.ENTRY_START_HHMM:
            ctx.log("skip: signal before entry start %d" % self.ENTRY_START_HHMM)
            return
        bull = s["side"] == "CE"
        d = 1 if bull else -1
        sl, sl_src = self._stop(s, bull)
        risk = (ltp - sl) * d
        if risk <= 0:
            ctx.log("skip %s: stop %.2f is not beyond index %.2f" % (s["side"], sl, ltp))
            return

        pick = ctx.nearest_itm(s["side"], expiry=self.EXPIRY)
        if not pick:
            ctx.log("skip %s: no ITM option for %s" % (s["side"], self.EXPIRY))
            return
        premium = float(pick.get("ltp") or ctx.ltp(pick["symbol"], pick["exchange"]) or 0)
        lotsize = int(pick.get("lotsize") or 1)
        if premium <= 0:
            ctx.log("skip %s: no premium for %s" % (s["side"], pick["symbol"]))
            return
        cash = ctx.available_cash()
        budget = cash * self.CAPITAL_FRACTION
        unit = self._unit_cost(ctx, pick["symbol"], pick["exchange"], premium)
        cost_per_lot = unit * lotsize
        lots = int(budget // cost_per_lot)
        ctx.log(
            "Available Cash = %.2f | Budget (%.0f%%) = %.2f | Budget Used = %.2f | "
            "Cost Per Lot = %.2f (price %.2f incl +%.0f%% buffer x lot %d) | Lots Allowed = %d"
            % (
                cash, self.CAPITAL_FRACTION * 100, budget, lots * cost_per_lot, cost_per_lot,
                unit, (self.PRICE_BUFFER - 1) * 100, lotsize, lots,
            )
        )
        if lots < 1:
            ctx.log("skip %s: budget cannot buy 1 lot" % s["side"])
            return

        qty = lots * lotsize
        ctx.subscribe(pick["symbol"], pick["exchange"])
        queue = self._plan("BUY", qty, lotsize)
        self.trade = {
            "dir": d,
            "side": s["side"],
            "symbol": pick["symbol"],
            "exchange": pick["exchange"],
            "lots": 0,
            "lots_allowed": lots,
            "lotsize": lotsize,
            "premium": premium,
            "cost_per_lot": cost_per_lot,
            "budget_left": budget,
            "entry_premium": premium,
            "entry_idx": ltp,
            "sl": sl,
            "risk": risk,
            "targets": [ltp + d * risk * k for k in (1, 2, 3)],
            "stage": 0,
            "t3_ts": 0,
            "live": False,
            "entering": True,
            "exiting": False,
            "queue": queue,
            "pending": 0,
            "base": 0,
            "next_at": 0.0,
            "fails": 0,
        }
        self._log_entry(ctx, s, bars, (by_pullback, by_swing), level, sl_src, pick, len(queue))
        self._pump(ctx)

    def _log_entry(self, ctx, s, bars, why, level, sl_src, pick, orders):
        t = self.trade
        by_pullback, by_swing = why
        bull = s["side"] == "CE"
        also = " (swing level also broken)" if by_pullback and by_swing else ""
        ctx.log(
            "ENTRY %s signal | Setup Type: %s%s | Reason for Entry: %s"
            % (
                s["side"], "Pullback" if by_pullback else "Swing Breakout", also,
                "crossover breakout" if by_pullback else "swing breakout",
            )
        )
        if by_pullback:
            ctx.log(
                "Pullback Entry Level = close %.2f broke crossover %s %.2f"
                % (bars[-1]["close"], "high" if bull else "low", s["high"] if bull else s["low"])
            )
        ctx.log(
            "Crossover time=%s high=%.2f low=%.2f | %s used for trigger=%s"
            % (
                self._hm(s["ts"]), s["high"], s["low"],
                "Swing High" if bull else "Swing Low", self._f(level),
            )
        )
        ctx.log(
            "Option %s strike=%s ATM=%s premium~%.2f | lots=%d in %d order(s)"
            % (pick["symbol"], pick.get("strike"), pick.get("atm_strike"), t["premium"], t["lots_allowed"], orders)
        )
        ctx.log(
            "Stop Loss=%.2f (source: %s) | Risk R=%.2f | index entry=%.2f | T1=%.2f T2=%.2f T3=%.2f"
            % (t["sl"], sl_src, t["risk"], t["entry_idx"], *t["targets"])
        )

    def _stop(self, s, bull):
        if bull:
            return s["low"], "Crossover Candle low"
        return s["high"], "Crossover Candle high"

    def _unit_cost(self, ctx, symbol, exchange, premium):
        live = ctx.ltp(symbol, exchange) or 0
        return max(premium, float(live)) * self.PRICE_BUFFER

    # Last check before each BUY so the broker never sees an unaffordable size.
    def _fit_buy(self, ctx, t, qty):
        lots = qty // t["lotsize"]
        cash = ctx.available_cash()
        per_lot = self._unit_cost(ctx, t["symbol"], t["exchange"], t["premium"]) * t["lotsize"]
        fit = int(min(lots, t["budget_left"] // per_lot, cash // per_lot)) if per_lot > 0 else 0
        ctx.log(
            "Final check: cash=%.2f budget left=%.2f cost/lot=%.2f -> %d of %d lot(s) affordable"
            % (cash, t["budget_left"], per_lot, fit, lots)
        )
        if fit < lots:
            t["queue"] = []
        if fit < 1:
            ctx.log("skip: not enough funds for another lot of %s" % t["symbol"])
            if t["base"] + t["pending"] <= 0:
                self.trade = None
            return 0
        t["budget_left"] -= fit * per_lot
        return fit * t["lotsize"]

    # -------------------------------------------------------- trade management

    def _plan(self, action, qty, lotsize):
        per = self.MAX_LOTS_PER_ORDER * lotsize
        sizes = []
        left = qty
        while left > 0:
            sizes.append(min(per, left))
            left -= sizes[-1]
        return [(action, q, i + 1, len(sizes)) for i, q in enumerate(sizes)]

    # Orders are queued and sent one per tick-gap; a hook cannot sleep or see fills.
    def _pump(self, ctx):
        t = self.trade
        backtest = getattr(ctx, "mode", "") == "backtest"
        while t["queue"] and (backtest or t["pending"] == 0):
            now = time.time()
            if not backtest and now < t["next_at"]:
                return
            action, qty, k, n = t["queue"].pop(0)
            if action == "BUY":
                qty = self._fit_buy(ctx, t, qty)
                if qty <= 0:
                    return
                ctx.buy(t["symbol"], t["exchange"], qty)
                t["pending"] += qty
            else:
                ctx.sell(t["symbol"], t["exchange"], qty)
                t["pending"] -= qty
            t["next_at"] = now + self.ORDER_GAP_SEC
            ctx.log(
                "Order %d/%d: %s %d lots (%d qty) %s"
                % (k, n, action, qty // t["lotsize"], qty, t["symbol"])
            )

    def _sync(self, ctx):
        t = self.trade
        pos = ctx.position(t["symbol"], t["exchange"])
        if t["pending"] != 0:
            target = t["base"] + t["pending"]
            if (t["pending"] > 0 and pos < target) or (t["pending"] < 0 and pos > target):
                self._order_failed(ctx, pos)
                return
            t["pending"] = 0
            t["fails"] = 0
            t["live"] = t["live"] or pos > 0
        t["base"] = pos

        if t["exiting"]:
            if t["queue"]:
                return
            if pos <= 0:
                ctx.log("exit complete: position verified flat (qty 0)")
                self.trade = None
            else:
                self._retry_exit(ctx, pos)
            return
        if t["live"] and pos <= 0:
            ctx.log("exit: %s position closed outside the strategy" % t["symbol"])
            self.trade = None
            return
        if t["entering"] and not t["queue"]:
            self._finish_entry(ctx)

    def _finish_entry(self, ctx):
        t = self.trade
        t["entering"] = False
        t["live"] = True
        t["lots"] = t["base"] // t["lotsize"]
        t["entry_premium"] = ctx.avg_price(t["symbol"], t["exchange"]) or t["premium"]
        ctx.log(
            "Lots Executed = %d (Lots Allowed = %d) | Cost Per Lot = %.2f"
            % (t["lots"], t["lots_allowed"], t["cost_per_lot"])
        )
        ctx.log(
            "Execution complete. Total lots = %d, avg premium %.2f"
            % (t["lots"], t["entry_premium"])
        )

    def _order_failed(self, ctx, pos):
        t = self.trade
        t["pending"] = 0
        t["base"] = pos
        ctx.log("order for %s not filled, position now %d qty" % (t["symbol"], pos))
        if t["exiting"]:
            if pos <= 0:
                self.trade = None
            else:
                self._retry_exit(ctx, pos)
            return
        t["queue"] = []
        if pos <= 0:
            self.trade = None
        elif t["entering"]:
            self._finish_entry(ctx)

    def _retry_exit(self, ctx, pos):
        t = self.trade
        t["fails"] += 1
        if t["fails"] > self.EXIT_MAX_RETRIES:
            ctx.log(
                "CRITICAL: Position still open. Manual intervention required. "
                "%s qty %d after %d retries" % (t["symbol"], pos, self.EXIT_MAX_RETRIES)
            )
            self.halted = True
            self.trade = None
            return
        ctx.log(
            "EXIT retry %d/%d: SELL %d qty %s"
            % (t["fails"], self.EXIT_MAX_RETRIES, pos, t["symbol"])
        )
        t["queue"] = self._plan("SELL", pos, t["lotsize"])
        t["next_at"] = 0.0

    def _manage_tick(self, ctx, ltp):
        t = self.trade
        d = t["dir"]
        if (ltp - t["sl"]) * d <= 0:
            kind = "Trailing Stop" if t["stage"] >= 3 else "Stop Loss"
            self._exit(
                ctx, "EXIT reason=%s | index %.2f vs SL %.2f (targets hit: %d)"
                % (kind, ltp, t["sl"], t["stage"])
            )
            return
        if t["entering"]:
            return
        while t["stage"] < 3 and (ltp - t["targets"][t["stage"]]) * d >= 0:
            k = t["stage"]
            t["stage"] = k + 1
            if k == 0:
                t["sl"] = t["entry_idx"]
                part = (t["lots"] + 1) // 2 if t["lots"] > 1 else 0
                if part > 0:
                    t["queue"] += self._plan("SELL", part * t["lotsize"], t["lotsize"])
                ctx.log(
                    "T1 (1R) hit at index %.2f: sold %d lot(s), SL -> breakeven %.2f"
                    % (ltp, part, t["sl"])
                )
            elif k == 1:
                t["sl"] = t["entry_idx"] + d * t["risk"]
                ctx.log("T2 (2R) hit at index %.2f: SL -> +1R %.2f" % (ltp, t["sl"]))
            else:
                t["sl"] = t["entry_idx"] + 2 * d * t["risk"]
                closed = ctx.closed_bars(self.sig[0], self.sig[1], self.INTERVAL)
                t["t3_ts"] = closed[-1]["open_ts"] if closed else 0
                ctx.log("T3 (3R) hit at index %.2f: SL -> +2R %.2f, swing trailing on" % (ltp, t["sl"]))

    def _trail(self, ctx, bars, ltp):
        t = self.trade
        d = t["dir"]
        p = len(bars) - 1 - self.SWING_RIGHT
        if p < self.SWING_LEFT or bars[-1]["open_ts"] <= t["t3_ts"]:
            return
        kind = "low" if d == 1 else "high"
        if not self._is_pivot(bars, p, kind):
            return
        level = bars[p][kind]
        if (level - t["sl"]) * d > 0 and (ltp - level) * d > 0:
            ctx.log("trail SL %.2f -> %.2f (new swing %s)" % (t["sl"], level, kind))
            t["sl"] = level

    def _exit(self, ctx, message):
        t = self.trade
        if t["exiting"]:
            return
        ctx.log(message)
        t["exiting"] = True
        t["entering"] = False
        t["fails"] = 0
        projected = t["base"] + t["pending"]
        t["queue"] = self._plan("SELL", projected, t["lotsize"]) if projected > 0 else []
        if t["queue"]:
            ctx.log("Exit plan: SELL %d qty in %d order(s)" % (projected, len(t["queue"])))
        if projected <= 0 and t["pending"] == 0:
            self.trade = None
