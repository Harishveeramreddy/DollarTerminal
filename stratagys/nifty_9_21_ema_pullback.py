"""Nifty 9-21 EMA pullback strategy (Trade Hunter playlist, codified).

Signals on Nifty SPOT 5-minute candles (configure underlying NIFTY /
NSE_INDEX in the wizard). EMA9/21 crossover arms direction only; entry
needs a valid EMA-touch pullback and a candle close beyond the pullback
extreme, EMA9 and the reference swing. See docs/9-21-ema-strategy.md.

Same script for paper (sandbox), backtest and live — mode only changes
the execution venue behind ``ctx`` (simulated vs Upstox via the existing
shared proxy). Live requires the strategy/run to be explicitly set live
in DollarTerminal; this script never decides the venue itself.

Sizing keeps the existing 80%-of-capital rule:
    lots = floor(0.80 * available_cash / (premium * lot_size))
In sandbox/paper the cash base is capped at PAPER_CAPITAL (Rs 20,000
default) so paper sizing matches Harish's capital even if the sandbox
ledger holds more. No daily loss limit (removed 2026-12-21): per-trade
SL, premium hard stop and max 2 trades/day are the loss controls.

Exits: spot SL beyond pullback extreme + 5 pts, target 2R spot, SL to
entry at +1R, premium hard stop, 60-minute time stop, square-off 15:15.
Re-entries / direct breakouts are shadow-logged only in v1.
"""

import math
from datetime import datetime, timedelta, timezone

from backend.strategy.structure_921 import Ema921Engine, Params

IST = timezone(timedelta(hours=5, minutes=30))


class Strategy:
    INTERVAL = "5m"
    EMA_FAST = 9
    EMA_SLOW = 21
    ATR_PERIOD = 14
    CAPITAL_FRACTION = 0.80
    PAPER_CAPITAL = 20000.0
    EXPIRY = "current_week"
    LOT_SIZE = 65
    ENTRY_START_HHMM = 930
    ENTRY_CUTOFF_HHMM = 1430
    SQUARE_OFF_HHMM = 1515
    HARD_EXIT_HHMM = 1515
    MAX_TRADES_PER_DAY = 2
    # Paper P&L realism (logging only; backtest engine models its own).
    CHARGES_PER_ORDER = 25.0
    SLIPPAGE_PTS_PER_SIDE = 1.0

    def __init__(self):
        self.engine = Ema921Engine(Params(
            max_trades_per_day=self.MAX_TRADES_PER_DAY,
            entry_start_hhmm=self.ENTRY_START_HHMM,
            entry_cutoff_hhmm=self.ENTRY_CUTOFF_HHMM,
            square_off_hhmm=self.SQUARE_OFF_HHMM,
        ))
        self.side = None
        self.opt = None
        self.phase = None  # None | PENDING_FILL | FULL | PENDING_EXIT
        self.entry_px = None
        self.entry_qty = 0
        self.exit_reason = None
        self._defer_resolve = False
        self._seen_fills = set()
        self._config_applied = False
        self._last_spot = None
        self._pending_plan = None

    # -- config -----------------------------------------------------------
    def _apply_runtime_config(self, ctx):
        if self._config_applied:
            return
        self._config_applied = True
        cfg = getattr(ctx, "config", None) or {}
        params = {}
        if isinstance(cfg, dict):
            for key in ("strategy", "strategy_params"):
                if isinstance(cfg.get(key), dict):
                    params.update(cfg[key])
        for name, value in params.items():
            attr = str(name).upper()
            if hasattr(type(self), attr) and attr.isupper():
                try:
                    setattr(self, attr, type(getattr(type(self), attr))(value))
                except (TypeError, ValueError):
                    pass
        # Rebuild engine params from (possibly overridden) class attrs.
        self.engine.params.max_trades_per_day = int(self.MAX_TRADES_PER_DAY)
        self.engine.params.entry_start_hhmm = int(self.ENTRY_START_HHMM)
        self.engine.params.entry_cutoff_hhmm = int(self.ENTRY_CUTOFF_HHMM)
        self.engine.params.square_off_hhmm = int(self.SQUARE_OFF_HHMM)

    # -- helpers ------------------------------------------------------------
    def _qty(self, ctx):
        if not self.opt:
            return 0
        try:
            return int(ctx.position(self.opt["symbol"], self.opt["exchange"]) or 0)
        except Exception:
            return 0

    def _order_pending(self, ctx):
        if not self.opt or not hasattr(ctx, "pending_orders"):
            return False
        symbol = str(self.opt["symbol"]).upper()
        exchange = str(self.opt["exchange"]).upper()
        for order in ctx.pending_orders() or []:
            if (str(order.get("symbol", "")).upper() == symbol
                    and str(order.get("exchange", "")).upper() == exchange):
                return True
        return False

    def _emit(self, ctx, event):
        ctx.log(event["message"])
        signal_event = getattr(ctx, "signal_event", None)
        if signal_event is not None:
            try:
                signal_event(event["kind"], event.get("payload") or {},
                             event["message"])
            except TypeError:
                signal_event(event["kind"], event.get("payload") or {})

    def _emit_all(self, ctx, events):
        for event in events:
            if event["kind"] == "ema921_trigger":
                self._pending_plan = event
            self._emit(ctx, event)

    def _day_and_hhmm(self, ts):
        dt = datetime.fromtimestamp(float(ts), IST)
        return dt.strftime("%Y-%m-%d"), dt.hour * 100 + dt.minute

    # -- lifecycle ----------------------------------------------------------
    def on_start(self, ctx):
        self._apply_runtime_config(ctx)
        ctx.subscribe(ctx.underlying, ctx.underlying_exchange)
        bars = ctx.candles(ctx.underlying, ctx.underlying_exchange,
                           self.INTERVAL, days=5)
        mode = str(getattr(ctx, "mode", "") or "").lower()
        ctx.log(
            "9-21 EMA pullback watching %s/%s spot %s (%d history bars) "
            "mode=%s entries %04d-%04d square-off %04d max %d trades/day "
            "sizing %.0f%% capital, no daily loss limit"
            % (ctx.underlying, ctx.underlying_exchange, self.INTERVAL,
               len(bars), mode or "?", self.ENTRY_START_HHMM,
               self.ENTRY_CUTOFF_HHMM, self.SQUARE_OFF_HHMM,
               self.MAX_TRADES_PER_DAY, self.CAPITAL_FRACTION * 100))
        if ctx.underlying_exchange.upper() not in ("NSE_INDEX", "BSE_INDEX"):
            ctx.log(
                "WARNING: underlying exchange %s is not an index exchange; "
                "signals are designed for spot index candles (NIFTY/NSE_INDEX)"
                % ctx.underlying_exchange)

    def on_tick(self, ctx, tick):
        self._apply_runtime_config(ctx)
        symbol = str(tick.get("symbol") or "")
        ts = tick.get("timestamp")
        try:
            ts_f = float(ts) if ts is not None else 0.0
        except (TypeError, ValueError):
            ts_f = 0.0
        if ts_f > 1e12:
            ts_f /= 1000.0
        now = ctx.now_ist()
        hhmm = int(now["hhmm"])
        day = self._day_and_hhmm(ts_f)[0] if ts_f else datetime.now(IST).strftime("%Y-%m-%d")

        self._consume_fills(ctx)
        self._resolve_pending(ctx)

        # Square-off / kill-switch path: flatten whatever is open.
        if hhmm >= self.SQUARE_OFF_HHMM:
            if self._qty(ctx) > 0 or self.phase in ("FULL", "PENDING_FILL"):
                self._exit(ctx, "square_off", ts_f)
            return

        is_spot = symbol.upper() == str(ctx.underlying).upper()
        if is_spot:
            try:
                self._last_spot = float(tick.get("ltp"))
            except (TypeError, ValueError):
                pass
            # Intrabar protective exits (SL before target: pessimistic).
            if self.phase == "FULL" and self._last_spot:
                premium = None
                if self.opt:
                    premium = ctx.ltp(self.opt["symbol"], self.opt["exchange"])
                events = self.engine.on_tick(
                    self._last_spot, premium, ts_f, hhmm)
                for event in events:
                    self._emit(ctx, event)
                    if event["kind"] == "ema921_exit":
                        self._exit(ctx, event["payload"].get("reason", "exit"),
                                   ts_f, already_logged=True)
                if events:
                    return
            closed = ctx.on_bar(tick, self.INTERVAL)
            if not closed:
                return
            bars = ctx.closed_bars(ctx.underlying, ctx.underlying_exchange,
                                   self.INTERVAL)
            if len(bars) < 2:
                return
            closes = [b["close"] for b in bars]
            ema_fast = ctx.ema(closes, self.EMA_FAST)
            ema_slow = ctx.ema(closes, self.EMA_SLOW)
            atr_series = ctx.atr(bars, self.ATR_PERIOD)
            atr = atr_series[-1] if atr_series else None
            bar_day, bar_hhmm = self._day_and_hhmm(
                closed.get("open_ts") or closed.get("timestamp") or ts_f)
            # Decision time is the candle close (open + interval).
            close_hhmm = bar_hhmm + 5
            if close_hhmm % 100 >= 60:
                close_hhmm += 40
            events = self.engine.on_candle(
                bars, ema_fast, ema_slow, atr, close_hhmm, bar_day)
            trigger = None
            for event in events:
                self._emit(ctx, event)
                if event["kind"] == "ema921_trigger":
                    trigger = event
                elif event["kind"] == "ema921_exit":
                    self._exit(ctx, event["payload"].get("reason", "exit"),
                               ts_f, already_logged=True)
            if trigger is not None:
                self._enter(ctx, trigger, ts_f, bar_day)

    # -- entry --------------------------------------------------------------
    def _enter(self, ctx, trigger, ts_f, day):
        plan = trigger["payload"]
        index = int(plan.get("bar_index") or 0)
        direction = plan.get("direction") or self.engine.direction
        option_type = "CE" if direction == "LONG" else "PE"
        if self.phase is not None or self._qty(ctx) > 0:
            self._emit(ctx, self.engine.reject_trigger("position_already_open", index))
            return
        atm_fn = getattr(ctx, "atm", None)
        pick = atm_fn(option_type, expiry=self.EXPIRY) if atm_fn else None
        if not pick:
            self._emit(ctx, self.engine.reject_trigger("no_atm_strike", index))
            return
        expiry_date = str(pick.get("expiry_date") or "")
        if expiry_date and expiry_date == day:
            self._emit(ctx, self.engine.reject_trigger("expiry_day", index))
            return
        premium = float(pick.get("ltp") or 0.0)
        if premium <= 0:
            premium = float(ctx.ltp(pick["symbol"], pick["exchange"]) or 0.0)
        if premium <= 0:
            self._emit(ctx, self.engine.reject_trigger("no_premium", index))
            return
        lot_size = int(pick.get("lotsize") or self.LOT_SIZE)
        cash = float(ctx.available_cash() or 0.0)
        mode = str(getattr(ctx, "mode", "") or "").lower()
        cash_base = cash
        if mode in ("sandbox", "paper", "backtest"):
            cash_base = min(cash, float(self.PAPER_CAPITAL))
        budget = cash_base * float(self.CAPITAL_FRACTION)
        cost_per_lot = premium * lot_size
        lots = int(math.floor(budget / cost_per_lot)) if cost_per_lot > 0 else 0
        if lots < 1:
            self._emit(ctx, self.engine.reject_trigger(
                "insufficient_capital_80pct", index))
            return
        qty = lots * lot_size
        # Near-ITM premium logged for later ATM-vs-ITM comparison.
        near_itm_premium = None
        try:
            near = ctx.nearest_itm(option_type, expiry=self.EXPIRY)
            if near:
                near_itm_premium = near.get("ltp")
        except Exception:
            near_itm_premium = None

        self.side = option_type
        self.opt = pick
        self.entry_px = premium
        self.entry_qty = qty
        ctx.buy(pick["symbol"], pick["exchange"], qty)
        ctx.subscribe(pick["symbol"], pick["exchange"])
        event = self.engine.confirm_entry(
            entry_premium=premium, qty=qty, lots=lots, ts=ts_f,
            symbol=pick["symbol"], strike=pick.get("strike"),
            expiry=pick.get("expiry"))
        event["payload"]["near_itm_premium"] = near_itm_premium
        event["payload"]["cash_base"] = round(cash_base, 2)
        event["payload"]["budget_80pct"] = round(budget, 2)
        event["payload"]["mode"] = mode
        self._emit(ctx, event)
        if getattr(ctx, "fills_inline", False):
            # Paper/backtest: fill is inline; confirm from position/avg.
            filled_qty = self._qty(ctx)
            avg = ctx.avg_price(pick["symbol"], pick["exchange"]) or premium
            if filled_qty > 0:
                self.entry_px = float(avg)
                self.entry_qty = filled_qty
                self.engine.update_entry_fill(self.entry_px, filled_qty)
                self.phase = "FULL"
                ctx.log("ENTRY FILL (paper) %s avg=%.2f qty=%d"
                        % (pick["symbol"], self.entry_px, filled_qty))
            else:
                ctx.log("entry not filled (paper) — no position, setup consumed")
                self._reset_trade()
                self.engine.force_exit("entry_not_filled", plan["entry_spot"], ts_f)
        else:
            # Live: order queued; resolve on following ticks (flagship pattern).
            self.phase = "PENDING_FILL"
            self._defer_resolve = True
            ctx.log("ENTRY SUBMITTED (live) %s lots=%d qty=%d waiting for fill"
                    % (pick["symbol"], lots, qty))

    # -- exit ---------------------------------------------------------------
    def _exit(self, ctx, reason, ts_f, already_logged=False):
        if self.phase == "PENDING_EXIT":
            return
        if not already_logged and self.engine.state == "IN_TRADE":
            spot = self._last_spot or self.engine.trade.get("entry_spot") or 0.0
            premium = None
            if self.opt:
                premium = ctx.ltp(self.opt["symbol"], self.opt["exchange"])
            event = self.engine.force_exit(reason, float(spot), ts_f, premium)
            if event:
                self._emit(ctx, event)
        qty = self._qty(ctx)
        if qty > 0:
            exit_premium = None
            if self.opt:
                exit_premium = ctx.ltp(self.opt["symbol"], self.opt["exchange"])
            self._log_paper_pnl(ctx, reason, exit_premium, qty)
            ctx.flatten()
            self.exit_reason = reason
            if getattr(ctx, "fills_inline", False):
                self._reset_trade()
            else:
                self.phase = "PENDING_EXIT"
                self._defer_resolve = True
        elif self.phase in ("FULL", "PENDING_FILL"):
            self._reset_trade()

    def _log_paper_pnl(self, ctx, reason, exit_premium, qty):
        mode = str(getattr(ctx, "mode", "") or "").lower()
        if mode not in ("sandbox", "paper", "backtest"):
            return
        if not exit_premium or not self.entry_px:
            return
        gross = (float(exit_premium) - float(self.entry_px)) * qty
        charges = 2.0 * float(self.CHARGES_PER_ORDER)
        slippage = 2.0 * float(self.SLIPPAGE_PTS_PER_SIDE) * qty
        net = gross - charges - slippage
        event = {
            "kind": "ema921_paper_pnl",
            "message": ("paper P&L reason=%s gross=%.2f charges=%.2f "
                        "slippage=%.2f net=%.2f"
                        % (reason, gross, charges, slippage, net)),
            "payload": {"reason": reason, "gross_pnl": round(gross, 2),
                        "charges": round(charges, 2),
                        "slippage": round(slippage, 2),
                        "net_pnl": round(net, 2), "qty": qty,
                        "entry_premium": self.entry_px,
                        "exit_premium": float(exit_premium)},
        }
        self._emit(ctx, event)

    def _reset_trade(self):
        self.side = None
        self.opt = None
        self.phase = None
        self.entry_px = None
        self.entry_qty = 0
        self.exit_reason = None

    # -- fill handling (live pending fills; paper fills inline) -------------
    def _consume_fills(self, ctx):
        if not hasattr(ctx, "fill_events"):
            return
        for event in ctx.fill_events() or []:
            event_id = event.get("id")
            if event_id is not None:
                if event_id in self._seen_fills:
                    continue
                self._seen_fills.add(event_id)
            if not self.opt:
                continue
            if str(event.get("symbol", "")).upper() != str(self.opt["symbol"]).upper():
                continue
            side = str(event.get("side") or event.get("action") or "").upper()
            try:
                price = float(event.get("fill_price") or 0.0)
            except (TypeError, ValueError):
                continue
            if price > 0 and side == "BUY" and self.phase == "PENDING_FILL":
                self.entry_px = price

    def _resolve_pending(self, ctx):
        defer = self._defer_resolve
        self._defer_resolve = False
        if self.phase == "PENDING_FILL":
            qty = self._qty(ctx)
            if qty > 0:
                avg = ctx.avg_price(self.opt["symbol"], self.opt["exchange"])
                if avg:
                    self.entry_px = float(avg)
                self.entry_qty = qty
                self.engine.update_entry_fill(self.entry_px or 0.0, qty)
                self.phase = "FULL"
                ctx.log("ENTRY FILL (live) %s avg=%.2f qty=%d"
                        % (self.opt["symbol"], self.entry_px or 0.0, qty))
            elif defer or self._order_pending(ctx):
                return
            elif not getattr(ctx, "fills_inline", False):
                ctx.log("entry not filled (live) — no position opened")
                spot = self._last_spot or 0.0
                self.engine.force_exit("entry_not_filled", float(spot), 0.0)
                self._reset_trade()
            return
        if self.phase == "PENDING_EXIT":
            if self._qty(ctx) <= 0:
                ctx.log("EXIT FILL (live) reason=%s" % (self.exit_reason or "exit"))
                self._reset_trade()
            elif defer or self._order_pending(ctx):
                return
            elif not getattr(ctx, "fills_inline", False):
                ctx.log("exit not filled (live) — retrying flatten")
                ctx.flatten()
                self._defer_resolve = True

    def on_stop(self, ctx):
        ctx.log("Strategy stopped - flattening position")
        if self._qty(ctx) > 0 or self.phase in ("FULL", "PENDING_FILL"):
            self._exit(ctx, "strategy_stop", 0.0)
        else:
            ctx.flatten()
