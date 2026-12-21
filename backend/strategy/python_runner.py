"""Restricted Python strategy runner.

``strategy_kind='code'`` strategies upload a ``class Strategy`` with
``on_start`` / ``on_tick`` / ``on_stop`` hooks instead of a leg basket.

The sandbox is intentionally narrow: only a small builtins set and a
whitelist of stdlib modules. User code cannot import ``os``, ``subprocess``,
sockets, ``talib``, or the rest of the OpenBull process. Indicators are
TA-Lib via ``ctx.ema`` / ``ctx.talib.RSI(...)``. Orders go through
``dispatch_order`` so sandbox vs live still applies.

This is self-hosted: the operator is running *their* script on *their*
machine. The restrictions stop accidental ``os.system`` and make the
hook contract obvious; they are not a hostile multi-tenant jail.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

from backend.events.strategy_events import (
    StrategySignalEvent,
    sanitize_signal_kind,
    sanitize_signal_payload,
)
from backend.services.market_data_cache import get_ltp_value
from backend.strategy.order_dispatch import dispatch_order
from backend.strategy import python_market
from backend.strategy import pnl_book
from backend.strategy.talib_indicators import IndicatorMixin

logger = logging.getLogger(__name__)

_LOG_BUFFER_MAX = 500
_log_buffers: dict[int, deque] = {}

DEFAULT_TEMPLATE = '''class Strategy:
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
    # Indicators are TA-Lib via ctx (do not import talib).
    # ctx.ema / ctx.rsi / ctx.atr / ctx.macd / ctx.bbands / ctx.vwap
    # or any function: ctx.talib.ADX(bars, timeperiod=14)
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
        ema5 = ctx.ema(closes, self.EMA_FAST)  # TA-Lib EMA
        ema9 = ctx.ema(closes, self.EMA_SLOW)
        # rsi14 = ctx.rsi(closes, 14)
        # atr14 = ctx.atr(bars, 14)
        # macd, signal, hist = ctx.macd(closes)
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
'''

_ALLOWED_IMPORTS = frozenset({
    "math", "datetime", "json", "collections", "decimal",
    "statistics", "time", "typing", "itertools", "functools",
})

# Exactly one first-party module may be imported by strategy code: the
# pure, I/O-free 9-21 EMA structure detector shared by paper/backtest/live.
# Everything else under backend.* stays blocked.
_ALLOWED_MODULES = frozenset({"backend.strategy.structure_921"})


def _import_allowed(name: str) -> bool:
    if name in _ALLOWED_MODULES:
        return True
    return (name or "").split(".", 1)[0] in _ALLOWED_IMPORTS

_SAFE_BUILTINS: dict[str, Any] = {
    "abs": abs, "all": all, "any": any, "bool": bool, "dict": dict,
    "enumerate": enumerate, "float": float, "int": int,
    "isinstance": isinstance, "len": len, "list": list, "max": max,
    "min": min, "range": range, "round": round, "set": set,
    "sorted": sorted, "str": str, "sum": sum, "tuple": tuple, "zip": zip,
    "type": type, "object": object, "hasattr": hasattr, "getattr": getattr,
    "Exception": Exception, "ValueError": ValueError, "TypeError": TypeError,
    "RuntimeError": RuntimeError,
    "__build_class__": __build_class__,
    "__name__": "__strategy__",
    "print": lambda *a, **k: logger.info("strategy print: %s", " ".join(str(x) for x in a)),
}


class StrategyCodeError(ValueError):
    """Raised when uploaded source fails compile / contract checks."""


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if not _import_allowed(name or ""):
        raise ImportError(
            f"Import of {name!r} is not allowed in strategy code. "
            f"Allowed: {sorted(_ALLOWED_IMPORTS)}"
        )
    return __import__(name, globals, locals, fromlist, level)


def validate_source(source: str) -> None:
    """Compile + contract-check without instantiating. Used at create/PATCH."""
    _compile_strategy_class(source)


def _compile_strategy_class(source: str) -> type:
    if not source or not source.strip():
        raise StrategyCodeError("source_code is empty")
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        raise StrategyCodeError(f"Python syntax error: {e}") from e
    for node in ast.walk(tree):
        # Allow only whitelisted imports — reject everything else at AST
        # so ``os.system`` cannot sneak in via ``from os import system``.
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _import_allowed(alias.name):
                    raise StrategyCodeError(
                        f"Import of {alias.name!r} is not allowed"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                raise StrategyCodeError("Relative imports are not allowed")
            if not _import_allowed(node.module or ""):
                raise StrategyCodeError(
                    f"Import from {node.module!r} is not allowed"
                )

    builtins_ns = dict(_SAFE_BUILTINS)
    builtins_ns["__import__"] = _safe_import
    ns: dict[str, Any] = {"__builtins__": builtins_ns, "__name__": "__strategy__"}
    try:
        exec(compile(tree, "<strategy>", "exec"), ns)  # noqa: S102 — restricted
    except StrategyCodeError:
        raise
    except Exception as e:
        raise StrategyCodeError(f"Failed to load strategy: {e}") from e

    cls = ns.get("Strategy")
    if not isinstance(cls, type):
        raise StrategyCodeError("Source must define a class named Strategy")
    return cls


class StrategyContext(IndicatorMixin):
    """Helpers exposed to user code. Order calls are queued, then flushed
    by the runner after the hook returns (avoids blocking the event loop)."""

    def __init__(
        self,
        *,
        underlying: str,
        underlying_exchange: str,
        product: str,
        mode: str,
        broker: Optional[str] = None,
        auth_token: Optional[str] = None,
        config: Optional[dict[str, Any]] = None,
        run_id: Optional[int] = None,
        user_id: Optional[int] = None,
        entry_hhmm: int = 930,
        exit_hhmm: int = 1500,
    ) -> None:
        self.underlying = underlying
        self.underlying_exchange = underlying_exchange
        self.product = product
        self.mode = mode
        self.broker = broker
        self.auth_token = auth_token
        self.config = config
        self.entry_hhmm = entry_hhmm
        self.exit_hhmm = exit_hhmm
        self._run_id = run_id
        self._user_id = user_id
        self._pending_orders: list[dict[str, Any]] = []
        self._pending_subs: list[tuple[str, str]] = []
        self._logs: list[str] = []
        self._signal_events: list[dict[str, Any]] = []
        self._flatten = False
        self._bars: dict[str, dict[str, Any]] = {}
        self._chain_cache: tuple[float, str, Optional[dict[str, Any]]] | None = None
        self._now_ts: Optional[float] = None

    def now_ist(self) -> dict[str, Any]:
        """Current IST clock for this tick (live) so scripts can square off at 15:15."""
        return python_market.ist_clock(self._now_ts)

    def buy(self, symbol: str, exchange: str, qty: int, product: str | None = None) -> None:
        self._orders("BUY", symbol, exchange, qty, product)

    def sell(self, symbol: str, exchange: str, qty: int, product: str | None = None) -> None:
        self._orders("SELL", symbol, exchange, qty, product)

    def flatten(self, reason: str = "flatten", price: float | None = None) -> None:
        self._flatten = True

    def avg_price(self, symbol: str, exchange: str) -> float | None:
        live = _runs.get(self._run_id) if self._run_id is not None else None
        if live is None:
            return None
        px = live.avg_entry.get((str(exchange).upper(), str(symbol).upper()))
        return float(px) if px else None

    def subscribe(self, symbol: str, exchange: str) -> None:
        self._pending_subs.append((str(exchange).upper(), str(symbol).upper()))

    def ltp(self, symbol: str, exchange: str) -> float | None:
        return get_ltp_value(symbol, exchange)

    def futures(self, expiry: str = "current_month") -> Optional[dict[str, Any]]:
        """Resolve the monthly (or ranked) futures contract for the underlying."""
        return python_market.resolve_futures(
            self.underlying, self.underlying_exchange, expiry,
        )

    def candles(
        self,
        symbol: str,
        exchange: str,
        interval: str = "5m",
        days: int = 5,
    ) -> list[dict[str, Any]]:
        """Load closed history bars and seed the live bar builder."""
        key = self._bar_key(symbol, exchange, interval)
        minutes = python_market.interval_minutes(interval)
        rows = python_market.fetch_candles(
            symbol=symbol,
            exchange=exchange,
            interval=interval,
            days=days,
            auth_token=self.auth_token,
            broker=self.broker,
            config=self.config,
        )
        now_open = python_market.bar_open_ts(time.time(), minutes)
        closed: list[dict[str, Any]] = []
        forming = None
        for row in rows:
            if row["open_ts"] >= now_open:
                forming = {
                    "open_ts": row["open_ts"],
                    "open": row["open"],
                    "high": row["high"],
                    "low": row["low"],
                    "close": row["close"],
                    "volume": row.get("volume") or 0,
                    "oi": row.get("oi") or 0,
                }
            else:
                closed.append(row)
        self._bars[key] = {"closed": closed[-python_market._MAX_CLOSED_BARS:], "forming": forming}
        return list(closed)

    def closed_bars(
        self, symbol: str, exchange: str, interval: str = "5m",
    ) -> list[dict[str, Any]]:
        state = self._bars.get(self._bar_key(symbol, exchange, interval))
        if not state:
            return []
        return list(state.get("closed") or [])

    def on_bar(self, tick: dict[str, Any], interval: str = "5m") -> Optional[dict[str, Any]]:
        """Feed a tick into the bar builder. Returns the just-closed bar, or None."""
        symbol = str(tick.get("symbol") or "")
        exchange = str(tick.get("exchange") or "")
        ltp = tick.get("ltp")
        if not symbol or not exchange or ltp is None:
            return None
        try:
            price = float(ltp)
        except (TypeError, ValueError):
            return None
        ts = tick.get("timestamp")
        try:
            ts_f = float(ts) if ts is not None else time.time()
        except (TypeError, ValueError):
            ts_f = time.time()
        minutes = python_market.interval_minutes(interval)
        open_ts = python_market.bar_open_ts(ts_f, minutes)
        key = self._bar_key(symbol, exchange, interval)
        state = self._bars.setdefault(key, {"closed": [], "forming": None})
        forming = state.get("forming")
        try:
            volume = int(float(tick.get("volume") or 0))
        except (TypeError, ValueError):
            volume = 0
        if forming is None:
            state["forming"] = {
                "open_ts": open_ts, "open": price, "high": price, "low": price,
                "close": price, "volume": volume,
            }
            return None
        if forming["open_ts"] == open_ts:
            forming["high"] = max(forming["high"], price)
            forming["low"] = min(forming["low"], price)
            forming["close"] = price
            forming["volume"] = max(int(forming.get("volume") or 0), volume)
            return None
        closed = {
            "timestamp": forming["open_ts"],
            "open_ts": forming["open_ts"],
            "open": forming["open"],
            "high": forming["high"],
            "low": forming["low"],
            "close": forming["close"],
            "volume": forming.get("volume") or 0,
        }
        state["closed"].append(closed)
        if len(state["closed"]) > python_market._MAX_CLOSED_BARS:
            state["closed"] = state["closed"][-python_market._MAX_CLOSED_BARS:]
        state["forming"] = {
            "open_ts": open_ts, "open": price, "high": price, "low": price,
            "close": price, "volume": volume,
        }
        return closed

    def highest_oi(
        self,
        option_type: str,
        expiry: str = "current_month",
        strike_count: int = 40,
    ) -> Optional[dict[str, Any]]:
        """Highest-OI strictly ITM CE or PE. ATM and OTM are never returned."""
        now = time.time()
        cache_key = f"itm:{option_type}:{expiry}:{strike_count}"
        if self._chain_cache and (now - self._chain_cache[0]) < python_market._CHAIN_TTL_SEC:
            if self._chain_cache[1] == cache_key:
                return self._chain_cache[2]
        pick = python_market.fetch_highest_oi(
            underlying=self.underlying,
            underlying_exchange=self.underlying_exchange,
            option_type=option_type,
            expiry_rank=expiry,
            strike_count=strike_count,
            auth_token=self.auth_token,
            broker=self.broker,
            config=self.config,
        )
        self._chain_cache = (now, cache_key, pick)
        return pick

    def nearest_itm(
        self,
        option_type: str,
        expiry: str = "current_month",
        strike_count: int = 40,
    ) -> Optional[dict[str, Any]]:
        """Closest strictly-ITM CE or PE that is quoted. ATM and OTM are never returned."""
        now = time.time()
        cache_key = f"near:{option_type}:{expiry}:{strike_count}"
        if self._chain_cache and (now - self._chain_cache[0]) < python_market._CHAIN_TTL_SEC:
            if self._chain_cache[1] == cache_key:
                return self._chain_cache[2]
        pick = python_market.fetch_nearest_itm(
            underlying=self.underlying,
            underlying_exchange=self.underlying_exchange,
            option_type=option_type,
            expiry_rank=expiry,
            strike_count=strike_count,
            auth_token=self.auth_token,
            broker=self.broker,
            config=self.config,
        )
        # A miss is often a cold symbol cache or a quote blip. Don't pin it
        # for the whole TTL or the next signal on this bar skips too.
        if pick is not None:
            self._chain_cache = (now, cache_key, pick)
        return pick

    def atm(
        self,
        option_type: str,
        expiry: str = "current_week",
        strike_count: int = 40,
    ) -> Optional[dict[str, Any]]:
        """ATM CE or PE (weekly by default) with a usable premium.

        Same pick shape as :meth:`nearest_itm` plus ISO ``expiry_date``
        and ``bid``/``ask`` when quoted; ``moneyness="ATM"``,
        ``selection="atm"``. Returns ``None`` when the chain is
        unavailable or the ATM leg is unpriced.
        """
        now = time.time()
        cache_key = f"atm:{option_type}:{expiry}:{strike_count}"
        if self._chain_cache and (now - self._chain_cache[0]) < python_market._CHAIN_TTL_SEC:
            if self._chain_cache[1] == cache_key:
                return self._chain_cache[2]
        pick = python_market.fetch_atm(
            underlying=self.underlying,
            underlying_exchange=self.underlying_exchange,
            option_type=option_type,
            expiry_rank=expiry,
            strike_count=strike_count,
            auth_token=self.auth_token,
            broker=self.broker,
            config=self.config,
        )
        # Like nearest_itm: never pin a miss for the whole TTL.
        if pick is not None:
            self._chain_cache = (now, cache_key, pick)
        return pick

    def available_cash(self) -> float:
        """Available cash for this run (sandbox ledger or live broker)."""
        live = _runs.get(self._run_id) if self._run_id is not None else None
        user_id = self._user_id or (live.user_id if live is not None else None)
        return python_market.fetch_available_cash(
            mode=self.mode,
            user_id=user_id,
            auth_token=self.auth_token,
            broker=self.broker,
            config=self.config,
        )

    def size_lots(
        self,
        premium: float,
        lotsize: int,
        fraction: float = 0.8,
    ) -> dict[str, Any]:
        """Lots that fit in ``fraction`` of available cash (default 80%)."""
        return python_market.size_lots(
            available=self.available_cash(),
            premium=premium,
            lotsize=lotsize,
            fraction=fraction,
        )

    def position(self, symbol: str | None = None, exchange: str | None = None) -> Any:
        """Net qty this run placed. Dict of all, or one (exchange, symbol) qty."""
        live = _runs.get(self._run_id) if self._run_id is not None else None
        if live is None:
            return {} if symbol is None else 0
        if symbol is None:
            return {f"{exch}:{sym}": qty for (exch, sym), qty in live.net.items() if qty}
        if not exchange:
            return 0
        return int(live.net.get((str(exchange).upper(), str(symbol).upper()), 0))

    @property
    def fills_inline(self) -> bool:
        return False

    def fill_events(self) -> list[dict[str, Any]]:
        live = _runs.get(self._run_id) if self._run_id is not None else None
        if live is None:
            return []
        return list(live.fill_events)

    def pending_orders(self) -> list[dict[str, Any]]:
        live = _runs.get(self._run_id) if self._run_id is not None else None
        if live is None:
            return []
        return [dict(row) for row in live.pending_orders]

    def day_realized_pnl(self) -> float:
        live = _runs.get(self._run_id) if self._run_id is not None else None
        if live is None:
            return 0.0
        return float(live.pnl_realized)

    def log(self, message: str) -> None:
        self._logs.append(str(message))
        logger.info("strategy[%s]: %s", self.underlying, message)

    def signal_event(
        self,
        kind: str,
        payload: Optional[dict[str, Any]] = None,
        message: str = "",
    ) -> None:
        """Queue a structured signal event for the audit trail.

        Flushed by the runner after the current hook (on_start / on_tick
        / on_stop) onto the event bus as topic ``strategy.<kind>``, so
        ``kind`` lands verbatim in ``SmStrategyEvent.kind`` — e.g.
        ``ctx.signal_event("ema921_trigger", {"spot": 25123.4}, "...")``.
        Kind is normalized to ``[a-z0-9_]`` (max 40 chars); payload is
        coerced to JSON-safe data and secret-looking keys are dropped.
        Never put credentials in the payload.
        """
        clean_payload = sanitize_signal_payload(payload or {})
        self._signal_events.append({
            "kind": sanitize_signal_kind(kind),
            "payload": clean_payload if isinstance(clean_payload, dict) else {"value": clean_payload},
            "message": str(message or ""),
        })

    def _bar_key(self, symbol: str, exchange: str, interval: str) -> str:
        return f"{str(exchange).upper()}:{str(symbol).upper()}:{interval}"

    def _orders(self, action: str, symbol: str, exchange: str, qty: int, product: str | None) -> None:
        qty_i = int(qty)
        if qty_i <= 0:
            raise ValueError("qty must be a positive integer")
        self._pending_orders.append({
            "symbol": str(symbol).upper(),
            "exchange": str(exchange).upper(),
            "action": action,
            "quantity": str(qty_i),
            "pricetype": "MARKET",
            "product": product or self.product,
            "price": "0",
            "trigger_price": "0",
        })


@dataclass
class _LiveRun:
    instance: Any
    ctx: StrategyContext
    strategy_id: int
    user_id: int
    mode: str
    broker: Optional[str]
    auth_token: Optional[str]
    config: Optional[dict[str, Any]]
    strategy_name: str
    net: dict[tuple[str, str], int] = field(default_factory=dict)
    avg_entry: dict[tuple[str, str], float] = field(default_factory=dict)
    pnl_realized: float = 0.0
    pnl_peak: float = 0.0
    pnl_trough: float = 0.0
    pnl_state: dict[str, Any] = field(default_factory=pnl_book.new_pnl_state)
    pending_orders: list[dict[str, Any]] = field(default_factory=list)
    fill_events: list[dict[str, Any]] = field(default_factory=list)


_runs: dict[int, _LiveRun] = {}


def parse_script_meta(source: str) -> dict[str, Any]:
    """Read INTERVAL / EMA / EXPIRY constants from the uploaded script."""
    src = source or ""

    def _str(name: str, default: str) -> str:
        m = re.search(rf"""(?:^|\n)\s*{name}\s*=\s*["']([^"']+)["']""", src)
        return m.group(1) if m else default

    def _int(name: str, default: int) -> int:
        m = re.search(rf"(?:^|\n)\s*{name}\s*=\s*(\d+)", src)
        return int(m.group(1)) if m else default

    interval = _str("INTERVAL", "5m")
    ema_fast = _int("EMA_FAST", 5)
    ema_slow = _int("EMA_SLOW", 9)
    from backend.strategy import talib_indicators
    return {
        "interval": interval,
        "interval_minutes": python_market.interval_minutes(interval),
        "ema_fast": ema_fast,
        "ema_slow": ema_slow,
        "expiry": _str("EXPIRY", "current_month"),
        "entry_start_hhmm": _int("ENTRY_START_HHMM", 930),
        "entry_cutoff_hhmm": _int("ENTRY_CUTOFF_HHMM", 1430),
        "square_off_hhmm": _int("SQUARE_OFF_HHMM", 0) or _int("HARD_EXIT_HHMM", 1500),
        "overlays": talib_indicators.parse_indicator_specs(
            src, ema_fast=ema_fast, ema_slow=ema_slow,
        ),
    }


def hhmm_from_time(value: Any) -> Optional[int]:
    """``datetime.time`` (or ``HH:MM`` string) to the engine's integer HHMM."""
    if value is None:
        return None
    hour = getattr(value, "hour", None)
    minute = getattr(value, "minute", None)
    if hour is not None and minute is not None:
        return int(hour) * 100 + int(minute)
    try:
        hh, _, mm = str(value).partition(":")
        return int(hh) * 100 + int(mm or 0)
    except ValueError:
        return None


def classify_log_phase(message: str) -> str:
    m = (message or "").lower()
    if m.startswith("order "):
        return "execute"
    if " rejected:" in m or m.startswith("no entry"):
        return "skip"
    if "flatten" in m or m.startswith("exit ") or " exit " in m:
        return "exit"
    if "entry" in m or "highest-oi" in m:
        return "entry"
    if "skip" in m:
        return "skip"
    if "bar close" in m or "ema5=" in m:
        return "scan"
    if "watching" in m or "available cash" in m or "history" in m:
        return "start"
    if "mtm" in m or "p&l" in m or "pnl" in m:
        return "pnl"
    return "info"


def recent_logs(strategy_id: int) -> list[dict[str, Any]]:
    return list(_log_buffers.get(int(strategy_id), []))


def live_forming_bar(
    strategy_id: int, symbol: str, exchange: str, interval: str,
) -> Optional[dict[str, Any]]:
    live = _live_for_strategy(strategy_id)
    if live is None:
        return None
    key = live.ctx._bar_key(symbol, exchange, interval)
    forming = (live.ctx._bars.get(key) or {}).get("forming")
    if not isinstance(forming, dict):
        return None
    return dict(forming)


def mtm_snapshot(strategy_id: int) -> Optional[dict[str, Any]]:
    live = _live_for_strategy(strategy_id)
    if live is None:
        return None
    return _mtm_payload(live)


def _live_for_strategy(strategy_id: int) -> Optional[_LiveRun]:
    sid = int(strategy_id)
    for live in _runs.values():
        if live.strategy_id == sid:
            return live
    return None


def _publish_logs(strategy_id: int, messages: list[str]) -> None:
    if not messages:
        return
    from backend.strategy import broadcast
    from backend.strategy.time_utils import format_ist, now_utc

    ts = format_ist(now_utc()) or ""
    buf = _log_buffers.setdefault(int(strategy_id), deque(maxlen=_LOG_BUFFER_MAX))
    for message in messages:
        item = {
            "ts_ist": ts,
            "phase": classify_log_phase(message),
            "message": str(message),
        }
        buf.append(item)
        broadcast.push_log(int(strategy_id), {"type": "log", **item})


def _flush_signal_events(live: _LiveRun, run_id: int) -> None:
    """Publish queued ``ctx.signal_event`` items on the event bus.

    Topic is ``strategy.<kind>`` (see :class:`StrategySignalEvent`), so
    the audit subscriber persists kind/payload/message to
    ``sm_strategy_event`` and the WS subscriber broadcasts it. Bus
    publish is non-blocking (thread-pool dispatch), like engine.py.
    """
    queued = list(live.ctx._signal_events)
    if not queued:
        return
    live.ctx._signal_events.clear()
    from backend.utils.event_bus import bus

    for item in queued:
        try:
            bus.publish(StrategySignalEvent(
                kind=item.get("kind") or "signal",
                user_id=live.user_id,
                strategy_id=live.strategy_id,
                run_id=run_id,
                severity="info",
                message=item.get("message") or "",
                payload=item.get("payload") or {},
            ))
        except Exception:
            logger.exception(
                "Failed to publish signal event kind=%s strategy_id=%s",
                item.get("kind"), live.strategy_id,
            )


def _publish_quote(live: _LiveRun, tick: dict[str, Any]) -> None:
    from backend.strategy import broadcast

    try:
        ltp = float(tick.get("ltp"))
    except (TypeError, ValueError):
        return
    ts = tick.get("timestamp")
    try:
        ts_f = float(ts) if ts is not None else time.time()
    except (TypeError, ValueError):
        ts_f = time.time()
    if ts_f > 1e12:
        ts_f /= 1000.0
    broadcast.push_quote(live.strategy_id, {
        "type": "quote",
        "symbol": str(tick.get("symbol") or ""),
        "exchange": str(tick.get("exchange") or ""),
        "ltp": ltp,
        "timestamp": ts_f,
    })


def _mtm_payload(live: _LiveRun) -> dict[str, Any]:
    unreal = 0.0
    legs: list[dict[str, Any]] = []
    for (exch, sym), qty in live.net.items():
        if not qty:
            continue
        ltp = get_ltp_value(sym, exch)
        avg = live.avg_entry.get((exch, sym))
        mtm = None
        if ltp is not None and avg is not None:
            mtm = (float(ltp) - float(avg)) * qty
            unreal += mtm
        legs.append({
            "leg_id": 1,
            "symbol": sym,
            "exchange": exch,
            "position": "B" if qty > 0 else "S",
            "qty": abs(qty),
            "entry_avg": avg,
            "ltp": ltp,
            "mtm": mtm,
            "status": "open",
        })
    total = live.pnl_realized + unreal
    live.pnl_peak = max(live.pnl_peak, total)
    live.pnl_trough = min(live.pnl_trough, total)
    return {
        "mtm_realized": live.pnl_realized,
        "mtm_unrealized": unreal,
        "mtm_total": total,
        "peak": live.pnl_peak,
        "trough": live.pnl_trough,
        "legs": legs,
    }


def _publish_mtm(live: _LiveRun) -> None:
    from backend.strategy import broadcast
    from backend.strategy.time_utils import format_ist, now_utc

    payload = _mtm_payload(live)
    broadcast.push_delta(live.strategy_id, {
        "type": "delta",
        "ts_ist": format_ist(now_utc()),
        "ts_ms_utc": int(now_utc().timestamp() * 1000),
        **payload,
    })


def _sync_book(live: _LiveRun) -> None:
    """Mirror fill-book positions onto the qty map ``ctx.position`` reads."""
    live.net.clear()
    live.avg_entry.clear()
    for key, pos in (live.pnl_state.get("positions") or {}).items():
        qty = int(pos.get("qty") or 0)
        if not qty:
            continue
        live.net[key] = qty
        if float(pos.get("avg_entry") or 0.0) > 0:
            live.avg_entry[key] = float(pos["avg_entry"])
    live.pnl_realized = float(live.pnl_state.get("day_realized") or 0.0)


def _remember_fill(live: _LiveRun, order_row: Any, result: dict[str, Any], action: str) -> None:
    if not result.get("applied") or not result.get("fill_qty") or not result.get("fill_price"):
        return
    order_id = order_row.broker_order_id or str(order_row.id)
    booked = int(order_row.filled_qty or result["fill_qty"])
    live.fill_events.append({
        "id": "%s:%s" % (order_id, booked),
        "order_id": order_id,
        "trade_id": None,
        "symbol": order_row.symbol,
        "exchange": order_row.exchange,
        "side": action,
        "quantity": int(result["fill_qty"]),
        "fill_price": float(result["fill_price"]),
        "timestamp": None,
        "status": order_row.status,
    })
    if len(live.fill_events) > 200:
        del live.fill_events[:-200]


def _absorb_order(live: _LiveRun, order_row: Any, action: str) -> dict[str, Any]:
    """Book a reconciled order. Quotes and unfilled accepts do not move P&L."""
    avg = None
    if order_row.avg_fill_price is not None:
        try:
            avg = float(order_row.avg_fill_price)
        except (TypeError, ValueError):
            avg = None
    result = pnl_book.apply_fill(live.pnl_state, {
        "order_id": order_row.broker_order_id or str(order_row.id),
        "exchange": order_row.exchange,
        "symbol": order_row.symbol,
        "action": action,
        "status": order_row.status,
        "filled_qty": int(order_row.filled_qty or 0),
        "avg_fill_price": avg,
    })
    _sync_book(live)
    _remember_fill(live, order_row, result, action)
    return result


def _log_order_result(logs: list[str], order_row: Any, result: dict[str, Any], kind: str, action: str, requested_qty: int) -> None:
    symbol = order_row.symbol
    if not result.get("applied"):
        if result.get("reason") == "already_booked":
            return
        if result.get("reason") in ("rejected", "cancelled"):
            logs.append(
                "order %s %s %s %s MARKET %s — no position change"
                % (kind, action, requested_qty, symbol, result["reason"])
            )
            return
        logs.append(
            "order %s %s %s %s MARKET accepted, not filled (status=%s) — no position change"
            % (kind, action, requested_qty, symbol, order_row.status or "open")
        )
        return
    logs.append(
        "order %s %s filled %d of %s @ %.2f"
        % (kind, action, int(result["fill_qty"]), symbol, float(result["fill_price"]))
    )
    if result.get("closed"):
        logs.append(
            "position closed  trade P&L %.2f  day P&L %.2f"
            % (result["trade_realized"], result["day_realized"])
        )
    elif result.get("partial"):
        logs.append(
            "partial exit %d @ %.2f  trade P&L %.2f  remaining %d"
            % (
                int(result["fill_qty"]),
                float(result["fill_price"]),
                result["trade_realized"],
                int(result["qty_after"]),
            )
        )


async def _reconcile_strategy_order(db: Any, live: _LiveRun, order_row: Any) -> None:
    from backend.strategy.engine import reconcile_order_fill

    await reconcile_order_fill(
        db,
        order_row=order_row,
        mode=live.mode,
        user_id=live.user_id,
        broker=live.broker,
        auth_token=live.auth_token,
    )


async def _poll_pending_orders(db: Any, live: _LiveRun, logs: list[str]) -> None:
    from backend.models.strategy_module import SmStrategyOrder

    still: list[dict[str, Any]] = []
    for item in list(live.pending_orders):
        row = await db.get(SmStrategyOrder, item.get("id"))
        if row is None:
            continue
        await _reconcile_strategy_order(db, live, row)
        await db.refresh(row)
        result = _absorb_order(live, row, str(row.action or item.get("action") or ""))
        if result.get("applied") or result.get("reason") in ("rejected", "cancelled"):
            _log_order_result(
                logs, row, result,
                str(item.get("kind") or "exit"),
                str(row.action or ""),
                int(item.get("qty") or row.qty or 0),
            )
        if (row.status or "") in ("open", "trigger_pending"):
            still.append(item)
    live.pending_orders = still


def _track_pending(live: _LiveRun, order_row: Any, kind: str) -> None:
    live.pending_orders = [row for row in live.pending_orders if row.get("id") != order_row.id]
    if (order_row.status or "") in ("open", "trigger_pending"):
        live.pending_orders.append({
            "id": order_row.id,
            "broker_order_id": order_row.broker_order_id,
            "symbol": order_row.symbol,
            "exchange": order_row.exchange,
            "action": order_row.action,
            "kind": kind,
            "qty": int(order_row.qty or 0),
        })


def _annotate_running_pnl(live: _LiveRun, logs: list[str]) -> None:
    if not any("bar close" in (m or "").lower() for m in logs):
        return
    if not any(qty for qty in live.net.values()):
        return
    snap = _mtm_payload(live)
    legs = snap.get("legs") or []
    label = ", ".join(
        "%s x%s" % (row.get("symbol"), row.get("qty")) for row in legs
    ) or "position"
    trade_open = 0.0
    for pos in (live.pnl_state.get("positions") or {}).values():
        if int(pos.get("qty") or 0):
            trade_open += float(pos.get("trade_realized") or 0.0)
    logs.append(
        "running P&L %s  unrealized=%.2f trade_realized=%.2f day_realized=%.2f"
        % (label, snap["mtm_unrealized"], trade_open, snap["mtm_realized"])
    )


def install(
    run_id: int,
    *,
    source: str,
    strategy_id: int,
    user_id: int,
    mode: str,
    broker: Optional[str],
    auth_token: Optional[str],
    config: Optional[dict[str, Any]],
    strategy_name: str,
    underlying: str,
    underlying_exchange: str,
    product: str,
    entry_time: Optional[Any] = None,
    exit_time: Optional[Any] = None,
) -> StrategyContext:
    cls = _compile_strategy_class(source)
    meta = parse_script_meta(source)
    ctx = StrategyContext(
        underlying=underlying,
        underlying_exchange=underlying_exchange,
        product=product or "MIS",
        mode=mode,
        broker=broker,
        auth_token=auth_token,
        config=config,
        run_id=run_id,
        user_id=user_id,
        entry_hhmm=hhmm_from_time(entry_time) or meta["entry_start_hhmm"],
        exit_hhmm=hhmm_from_time(exit_time) or meta["square_off_hhmm"],
    )
    _runs[run_id] = _LiveRun(
        instance=cls(),
        ctx=ctx,
        strategy_id=strategy_id,
        user_id=user_id,
        mode=mode,
        broker=broker,
        auth_token=auth_token,
        config=config,
        strategy_name=strategy_name,
    )
    return ctx


def uninstall(run_id: int) -> None:
    _runs.pop(run_id, None)


async def call_start(run_id: int) -> dict[str, Any]:
    live = _runs.get(run_id)
    if live is None:
        return {"orders": [], "subs": [], "logs": []}
    await _call_hook(live.instance, "on_start", live.ctx)
    return await _flush(run_id)


async def call_tick(run_id: int, tick: dict[str, Any]) -> dict[str, Any]:
    live = _runs.get(run_id)
    if live is None:
        return {"orders": [], "subs": [], "logs": []}
    try:
        live.ctx._now_ts = float(tick["timestamp"]) if tick.get("timestamp") is not None else time.time()
    except (TypeError, ValueError):
        live.ctx._now_ts = time.time()
    await _call_hook(live.instance, "on_tick", live.ctx, tick)
    result = await _flush(run_id)
    _publish_quote(live, tick)
    _publish_mtm(live)
    return result


async def call_stop(run_id: int) -> dict[str, Any]:
    live = _runs.get(run_id)
    if live is None:
        return {"orders": [], "subs": [], "logs": []}
    live.ctx.log("stopping — flattening remaining positions")
    await _call_hook(live.instance, "on_stop", live.ctx)
    live.ctx.flatten()
    result = await _flush(run_id)
    uninstall(run_id)
    return result


async def _call_hook(instance: Any, name: str, *args: Any) -> None:
    fn = getattr(instance, name, None)
    if fn is None:
        return
    try:
        result = fn(*args)
        if asyncio.iscoroutine(result):
            await asyncio.wait_for(result, timeout=2.0)
    except Exception as exc:
        logger.exception("Strategy hook %s raised", name)
        ctx = args[0] if args else None
        log = getattr(ctx, "log", None)
        if callable(log) and name in ("on_start", "on_tick", "on_stop"):
            log("%s failed: %s" % (name, exc))


async def _flush(run_id: int) -> dict[str, Any]:
    from backend.database import async_session
    from backend.strategy import repository as repo, tick_feed

    live = _runs.get(run_id)
    if live is None:
        return {"orders": [], "subs": [], "logs": []}

    ctx = live.ctx
    placed: list[dict[str, Any]] = []
    logs = list(ctx._logs)
    ctx._logs.clear()

    if ctx._flatten:
        ctx._flatten = False
        open_n = sum(1 for q in live.net.values() if q)
        if open_n:
            logs.append("flattening %d open position(s) MARKET" % open_n)
        for (exch, sym), qty in list(live.net.items()):
            if qty == 0:
                continue
            action = "SELL" if qty > 0 else "BUY"
            ctx._pending_orders.append({
                "symbol": sym,
                "exchange": exch,
                "action": action,
                "quantity": str(abs(qty)),
                "pricetype": "MARKET",
                "product": ctx.product,
                "price": "0",
                "trigger_price": "0",
            })

    subs = list(ctx._pending_subs)
    ctx._pending_subs.clear()
    if subs:
        tick_feed.add_run_subscriptions(run_id, subs)

    orders = list(ctx._pending_orders)
    ctx._pending_orders.clear()
    if not orders and not live.pending_orders:
        _annotate_running_pnl(live, logs)
        _publish_logs(live.strategy_id, logs)
        _flush_signal_events(live, run_id)
        return {"orders": placed, "subs": subs, "logs": logs}

    async with async_session() as db:
        if live.pending_orders:
            await _poll_pending_orders(db, live, logs)
        for order_data in orders:
            order_data = {**order_data, "strategy": live.strategy_name}
            qty = int(order_data["quantity"])
            action = str(order_data["action"]).upper()
            key = (order_data["exchange"], order_data["symbol"])
            prev_qty = live.net.get(key, 0)
            kind = "entry"
            if action == "SELL" and prev_qty > 0:
                kind = "exit"
            elif action == "BUY" and prev_qty < 0:
                kind = "exit"
            ok, response, _status = dispatch_order(
                mode=live.mode,
                user_id=live.user_id,
                order_data=order_data,
                auth_token=live.auth_token,
                broker=live.broker,
                config=live.config,
            )
            broker_order_id = response.get("orderid") if isinstance(response, dict) else None
            order_row = await repo.record_order(
                db,
                run_id=run_id,
                leg_id=1,
                kind=kind,
                symbol=order_data["symbol"],
                exchange=order_data["exchange"],
                action=action,
                qty=qty,
                pricetype="MARKET",
                broker_order_id=broker_order_id,
                status="open" if ok else "rejected",
                reject_reason=None if ok else (response.get("message") if isinstance(response, dict) else "rejected"),
            )
            msg = None if ok else (
                response.get("message") if isinstance(response, dict) else "rejected"
            )
            if ok:
                await _reconcile_strategy_order(db, live, order_row)
                await db.refresh(order_row)
                result = _absorb_order(live, order_row, action)
                _log_order_result(logs, order_row, result, kind, action, qty)
                _track_pending(live, order_row, kind)
                placed_status = "filled" if result.get("applied") else "accepted"
            else:
                placed_status = "rejected"
                logs.append(
                    "order %s %s %s %s MARKET rejected: %s"
                    % (kind, action, qty, order_data["symbol"], msg or "rejected")
                )
            placed.append({
                "symbol": order_data["symbol"],
                "exchange": order_data["exchange"],
                "action": action,
                "qty": qty,
                "status": placed_status,
                "message": msg,
            })
        await db.commit()

    _annotate_running_pnl(live, logs)
    _publish_logs(live.strategy_id, logs)
    _flush_signal_events(live, run_id)
    _publish_mtm(live)
    return {"orders": placed, "subs": subs, "logs": logs}
