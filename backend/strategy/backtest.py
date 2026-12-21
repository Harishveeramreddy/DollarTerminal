"""Walk-forward backtest for ``strategy_kind='code'`` scripts.

Honesty rules (do not "make the curve look good"):

* The uploaded ``Strategy`` class is executed as-is — the exact same script
  as paper/live. Signals are not re-implemented. Spot index bars
  (``underlying``/``underlying_exchange``, e.g. NIFTY/NSE_INDEX) are replayed
  as spot ticks alongside the futures ticks when spot history exists, so
  spot-signal scripts see the same tick symbols as live.
* Replay ticks are stamped at the bar **close** (``open_ts + interval``) with
  ``ltp`` = that bar's close, so ``now_ist()``/``on_tick`` never see a close
  at the bar's open time. ``candles()``/``ltp()``/``bar_asof()`` only expose
  bars fully closed by ``now_ts`` (``open_ts + interval <= now_ts``).
* MARKET fills use the first option bar open at/after the signal timestamp
  (a signal on a bar close fills at the next bar's open), same session only.
  Missing bar → skip, never a guess (forced flatten/expiry may fall back to
  the last closed close so a position is never carried overnight silently).
* Strike selection: ``ctx.nearest_itm()``/``ctx.highest_oi()`` are strictly
  ITM vs the futures print; ``ctx.atm()`` picks the ATM strike vs the last
  closed spot close when spot history is available, else the futures close
  (the basis is recorded on the returned row).
* Sizing premium is the last option close at or before the signal.
* **Realistic mode is ON by default**: fills are moved adversely by
  slippage + half the spread, and brokerage/STT/exchange/GST/stamp/SEBI
  charges (configurable estimates, see ``BacktestContext._charges``) are
  deducted from cash on every fill. Trade ``pnl`` is net; ``gross_pnl`` and
  ``charges`` are kept per trade. Set
  ``config["backtest"]["realistic"] = False`` for the legacy gross mode —
  old gross results are NOT comparable to realistic ones; expect realistic
  P&L to be lower, especially across many small trades.
* Intrabar SL/target ordering is unknowable from OHLC: ``resolve_intrabar``
  is pessimistic (stop-loss wins when both are inside one bar).
* Contracts not in the symbol master / not fetchable are skipped, not interpolated.
* Lots still open at the **option** expiry (weekly Tuesday for NIFTY
  ``current_week``, otherwise monthly) close at next open, else last close,
  else intrinsic vs the futures close (cash-settled index assumption).
* Session (IST): no new BUY before 09:30 or after 14:30; flatten at 15:00.
"""

from __future__ import annotations

import calendar
import logging
import math
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from backend.services.history_service import get_history_with_auth
from backend.services.market_data_service import _run_query
from backend.services.option_symbol_service import _format_strike, _lookup_option_in_db
from backend.strategy import python_market, python_runner
from backend.strategy.talib_indicators import IndicatorMixin
from backend.strategy.time_utils import format_ist

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

_STRIKE_STEP = {
    "NIFTY": 50, "BANKNIFTY": 100, "FINNIFTY": 50,
    "MIDCPNIFTY": 25, "SENSEX": 100, "BANKEX": 100,
}
# Fallback only — the symbol master's lotsize is preferred wherever a
# contract is in the master. Historical lot-size changes are NOT modelled:
# a multi-month backtest uses today's master/fallback lot for every month,
# which over/under-states qty (and P&L) for months traded at a different lot.
_LOT_FALLBACK = {
    "NIFTY": 65, "BANKNIFTY": 30, "FINNIFTY": 65,
    "MIDCPNIFTY": 120, "SENSEX": 20, "BANKEX": 30,
}
# These indexes no longer list weekly options. A backtest must use the
# monthly expiry (the last expiry of the calendar month), never a Tuesday weekly.
_MONTHLY_ONLY = {"BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BANKEX"}


def _ist_dt(ts: float) -> datetime:
    return datetime.fromtimestamp(float(ts), IST)


def _ist_date(ts: float) -> date:
    return _ist_dt(ts).date()


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = calendar.monthrange(year, month)[1]
    d = date(year, month, last)
    while d.weekday() != weekday:
        d -= timedelta(days=1)
    return d


def _month_candidates(year: int, month: int) -> list[date]:
    seen: list[date] = []
    for wd in (1, 2, 3):  # Tue / Wed / Thu (NSE monthly expiry changes)
        d = _last_weekday(year, month, wd)
        if d not in seen:
            seen.append(d)
    return seen


def _compact(d: date) -> str:
    return d.strftime("%d%b%y").upper()


_FYERS_MONTH_CODE = {
    1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 6: "6",
    7: "7", 8: "8", 9: "9", 10: "O", 11: "N", 12: "D",
}

_OPENALGO_DERIV = re.compile(
    r"^(?P<base>[A-Z]+)(?P<exp>\d{2}[A-Z]{3}\d{2})"
    r"(?:(?P<strike>\d+(?:\.\d+)?)(?P<opt>CE|PE)|FUT)$"
)


def _fmt_hhmm(n: int) -> str:
    n = int(n)
    return f"{n // 100:02d}:{n % 100:02d}"


_OPT_EXPIRY_IN_SYMBOL = re.compile(r"(\d{2}[A-Z]{3}\d{2})")


def _next_weekday(d: date, weekday: int) -> date:
    """The weekday (Mon=0) on or after ``d``."""
    return d + timedelta(days=(weekday - d.weekday()) % 7)


def _is_month_end_expiry(d: date) -> bool:
    """True when ``d`` is the last occurrence of its weekday in the month."""
    return (d + timedelta(days=7)).month != d.month


def _parse_expiry_date(raw: str) -> Optional[date]:
    s = (raw or "").strip().upper()
    for fmt in ("%d-%b-%y", "%d%b%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _option_expiry_from_symbol(symbol: str) -> Optional[date]:
    m = _OPT_EXPIRY_IN_SYMBOL.search((symbol or "").upper())
    if not m:
        return None
    return _parse_expiry_date(m.group(1))


def _listed_option_expiries(base: str, exchange: str) -> list[date]:
    rows = _run_query(
        "SELECT DISTINCT expiry FROM symtoken "
        "WHERE symbol LIKE :pat AND exchange = :exch "
        "AND instrumenttype IN ('CE','PE') "
        "AND expiry IS NOT NULL AND expiry != ''",
        {"pat": f"{base}%", "exch": exchange},
    )
    out: list[date] = []
    seen: set[date] = set()
    for (exp,) in rows:
        parsed = _parse_expiry_date(str(exp or ""))
        if parsed is None or parsed in seen:
            continue
        seen.add(parsed)
        out.append(parsed)
    out.sort()
    return out


def _to_fyers_symbol(symbol: str) -> Optional[str]:
    """OpenAlgo derivative symbol → Fyers native.

    Fyers drops the day for monthly contracts (``NIFTY25OCT25000CE``) and uses a
    ``YY`` + single-char month code + ``DD`` stem for weeklies
    (``NIFTY25O2825000CE``, month codes Jan-Sep ``1``-``9``, Oct ``O``, Nov ``N``,
    Dec ``D``). Futures are always monthly: ``NIFTY25OCTFUT``.
    """
    m = _OPENALGO_DERIV.match((symbol or "").upper())
    if not m:
        return None
    expiry = _parse_expiry_date(m.group("exp"))
    if expiry is None:
        return None
    base = m.group("base")
    yy = expiry.strftime("%y")
    mmm = expiry.strftime("%b").upper()
    if m.group("opt") is None:
        return f"{base}{yy}{mmm}FUT"
    if _is_month_end_expiry(expiry):
        stem = f"{yy}{mmm}"
    else:
        stem = f"{yy}{_FYERS_MONTH_CODE[expiry.month]}{expiry.day:02d}"
    return f"{base}{stem}{m.group('strike')}{m.group('opt')}"


def _weekly_ladder(asof: date) -> list[date]:
    """Tuesday expiries from ``asof`` through the end of the following month."""
    end = _shift_month(date(asof.year, asof.month, 1), 2)
    out: list[date] = []
    d = _next_weekday(asof, 1)
    while d < end:
        out.append(d)
        d += timedelta(days=7)
    return out


def _resolve_option_compact(
    rank: str,
    asof: date,
    listed: list[date],
    monthly_compact: str,
    underlying: str = "",
) -> str:
    """Concrete ``DDMMMYY`` for an option expiry rank as of ``asof``.

    ``listed`` is the live symbol master plus Upstox expired expiries. Entries
    beyond a 45-day horizon are ignored so a later weekly cannot be pulled into
    an older replay. If nothing is listed in that window, a Tuesday ladder is
    used instead.

    Bank Nifty, Fin Nifty, Midcap Nifty, and Bankex are monthly-only. They
    always use the futures month expiry, even if the script asks for a week.
    """
    if (underlying or "").upper() in _MONTHLY_ONLY:
        return monthly_compact
    r = (rank or "current_month").strip().lower()
    if r not in ("current_week", "weekly", "next_week"):
        return monthly_compact
    horizon = asof + timedelta(days=45)
    # Nearest listed expiry, including the month-end Tuesday. That date is the
    # weekly contract for that week; skipping it jumps current_week forward.
    weeklies = [d for d in listed if asof <= d <= horizon]
    if not weeklies:
        weeklies = _weekly_ladder(asof)
    if not weeklies:
        return monthly_compact
    idx = 1 if r == "next_week" else 0
    if idx < len(weeklies):
        return _compact(weeklies[idx])
    return _compact(weeklies[-1] + timedelta(days=7))


def _shift_month(d: date, n: int) -> date:
    y, m = d.year, d.month + n
    y += (m - 1) // 12
    m = (m - 1) % 12 + 1
    return date(y, m, 1)


def _as_bar(row: dict[str, Any], minutes: int) -> Optional[dict[str, Any]]:
    try:
        ts = float(row["timestamp"])
        close = float(row["close"])
    except (KeyError, TypeError, ValueError):
        return None
    try:
        oi_i = int(float(row.get("oi") or 0))
    except (TypeError, ValueError):
        oi_i = 0
    try:
        volume = int(float(row.get("volume") or 0))
    except (TypeError, ValueError):
        volume = 0
    return {
        "timestamp": int(ts),
        "open_ts": python_market.bar_open_ts(ts, minutes),
        "open": float(row.get("open") or close),
        "high": float(row.get("high") or close),
        "low": float(row.get("low") or close),
        "close": close,
        "volume": volume,
        "oi": oi_i,
    }


class HistoryHub:
    """Cached broker history. Never invents candles."""

    def __init__(self, *, auth_token: str, broker: str, config: Optional[dict[str, Any]]) -> None:
        self.auth_token = auth_token
        self.broker = broker
        self.config = config
        self._cache: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        self._failed: set[tuple[str, str, str]] = set()
        self._last_broker_symbol: Optional[str] = None
        self._expired: Any = None
        self.fetches = 0
        self.missing: list[str] = []

    def bars(
        self, symbol: str, exchange: str, interval: str, start: date, end: date,
    ) -> list[dict[str, Any]]:
        key = (symbol.upper(), exchange.upper(), interval)
        if key in self._failed:
            return []
        if key not in self._cache:
            rows = self._fetch(symbol, exchange, interval, start, end)
            if not rows:
                self._failed.add(key)
                tried = self._last_broker_symbol
                self.missing.append(
                    f"{exchange}:{symbol} ({interval})"
                    + (f" — tried {tried}" if tried else "")
                )
            self._cache[key] = rows
        return self._cache[key]

    def _fetch(
        self, symbol: str, exchange: str, interval: str, start: date, end: date,
    ) -> list[dict[str, Any]]:
        self.fetches += 1
        self._last_broker_symbol = None
        hist_interval = "D" if interval.lower() in ("d", "1d", "day") else interval
        ok, payload, _ = get_history_with_auth(
            symbol=symbol, exchange=exchange, interval=hist_interval,
            start_date=start.isoformat(), end_date=end.isoformat(),
            auth_token=self.auth_token, broker=self.broker, config=self.config,
        )
        rows = payload.get("data") if ok and isinstance(payload, dict) else None
        if not isinstance(rows, list) or not rows:
            rows = self._fyers_fallback(symbol, exchange, hist_interval, start, end)
        if not rows:
            rows = self._upstox_expired(symbol, exchange, hist_interval, start, end)
        minutes = python_market.interval_minutes("1d" if hist_interval == "D" else interval)
        out: list[dict[str, Any]] = []
        seen: set[int] = set()
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            bar = _as_bar(row, minutes)
            if bar is None or bar["open_ts"] in seen:
                continue
            seen.add(bar["open_ts"])
            out.append(bar)
        out.sort(key=lambda b: b["open_ts"])
        return out

    def _fyers_fallback(
        self, symbol: str, exchange: str, interval: str, start: date, end: date,
    ) -> list[dict[str, Any]]:
        if (self.broker or "").lower() != "fyers":
            return []
        if exchange.upper() == "NFO":
            prefix = "NSE"
        elif exchange.upper() == "BFO":
            prefix = "BSE"
        else:
            return []
        native = _to_fyers_symbol(symbol)
        if native is None:
            return []
        br = f"{prefix}:{native}"
        self._last_broker_symbol = br
        try:
            from backend.broker.fyers.api import data as fyers_data
        except Exception:
            return []
        resolution = fyers_data.TIMEFRAME_MAP.get(interval)
        if not resolution:
            return []
        encoded = urllib.parse.quote(br)
        enable_oi = exchange.upper() in ("NFO", "BFO", "MCX")
        chunk = 300 if resolution == "1D" else 60
        out: list[dict[str, Any]] = []
        cur = start
        while cur <= end:
            chunk_end = min(cur + timedelta(days=chunk - 1), end)
            endpoint = (
                f"/data/history?symbol={encoded}&resolution={resolution}"
                f"&date_format=1&range_from={cur.isoformat()}"
                f"&range_to={chunk_end.isoformat()}&cont_flag=1"
            )
            if enable_oi:
                endpoint += "&oi_flag=1"
            try:
                resp = fyers_data._api_get(endpoint, self.auth_token)
            except Exception:
                logger.debug("fyers fallback failed for %s", br, exc_info=True)
                cur = chunk_end + timedelta(days=1)
                time.sleep(0.15)
                continue
            if resp.get("s") != "ok":
                cur = chunk_end + timedelta(days=1)
                time.sleep(0.15)
                continue
            for c in resp.get("candles") or []:
                if not isinstance(c, (list, tuple)) or len(c) < 5:
                    continue
                out.append({
                    "timestamp": int(c[0]),
                    "open": float(c[1]), "high": float(c[2]),
                    "low": float(c[3]), "close": float(c[4]),
                    "oi": int(c[6]) if len(c) > 6 and c[6] is not None else 0,
                })
            time.sleep(0.15)
            cur = chunk_end + timedelta(days=1)
        return out

    def expired_client(self) -> Any:
        if self._expired is None and (self.broker or "").lower() == "upstox":
            from backend.broker.upstox.api.expired import ExpiredClient

            self._expired = ExpiredClient(self.auth_token)
        return self._expired

    def _upstox_expired(
        self, symbol: str, exchange: str, interval: str, start: date, end: date,
    ) -> list[dict[str, Any]]:
        """Candles for a settled future or monthly option via Upstox."""
        if (self.broker or "").lower() != "upstox":
            return []
        if exchange.upper() not in ("NFO", "BFO"):
            return []
        parsed = _OPENALGO_DERIV.match((symbol or "").upper())
        if parsed is None:
            return []
        expiry = _parse_expiry_date(parsed.group("exp"))
        if expiry is None:
            return []
        client = self.expired_client()
        if client is None:
            return []
        base = parsed.group("base")
        monthly_only = base in _MONTHLY_ONLY
        if parsed.group("opt"):
            try:
                strike = float(parsed.group("strike"))
            except (TypeError, ValueError):
                return []
            token = client.option_key(
                base, expiry, strike, parsed.group("opt"), monthly_only=monthly_only,
            )
        else:
            token = client.future_key(base, expiry)
        if not token:
            return []
        self._last_broker_symbol = token
        rows = client.candles(token, interval, start, end)
        if rows:
            logger.info(
                "Upstox expired history %s %s..%s -> %d bars",
                symbol, start.isoformat(), end.isoformat(), len(rows),
            )
        return rows


def _session_bars(bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for b in bars:
        dt = _ist_dt(b["open_ts"])
        minutes = dt.hour * 60 + dt.minute
        if 9 * 60 + 15 <= minutes <= 15 * 60 + 25:
            out.append(b)
    return out


def _bar_closed_by(bar: dict[str, Any], interval: str, asof: float) -> bool:
    """True only when ``bar`` had fully closed by ``asof`` (no look-ahead).

    The old ``open_ts < asof`` test exposed a still-forming bar's close to
    any query made inside that bar. Daily bars close at session end, so a
    daily bar is only visible from the next calendar day.
    """
    if (interval or "").strip().lower() in ("d", "1d", "day"):
        return _ist_date(bar["open_ts"]) < _ist_date(asof)
    minutes = python_market.interval_minutes(interval)
    return float(bar["open_ts"]) + minutes * 60 <= float(asof)


def resolve_intrabar(
    bar: dict[str, Any],
    sl_price: float | None,
    target_price: float | None,
    direction: str = "long",
) -> Optional[str]:
    """Which of SL/target a single OHLC bar hit first: ``"sl"``/``"target"``/None.

    OHLC cannot reveal the intrabar path, so when both levels are inside the
    bar's range the stop-loss is assumed to have hit first (pessimistic).
    Strategies should apply the same ordering on live ticks/candles so
    backtest and live agree on ambiguous bars.
    """
    try:
        high = float(bar["high"])
        low = float(bar["low"])
    except (KeyError, TypeError, ValueError):
        return None
    if (direction or "long").strip().lower() in ("short", "sell", "pe_short"):
        sl_hit = sl_price is not None and high >= float(sl_price)
        target_hit = target_price is not None and low <= float(target_price)
    else:
        sl_hit = sl_price is not None and low <= float(sl_price)
        target_hit = target_price is not None and high >= float(target_price)
    if sl_hit:
        return "sl"
    if target_hit:
        return "target"
    return None


# Realistic-mode cost defaults. Percentages are % of premium turnover.
# STT 0.1% on the sell side is the current options rate (post Oct-2024);
# exchange ~0.035% (NSE options), GST 18% on brokerage+exchange+SEBI,
# stamp 0.003% buy side, SEBI 0.0001% (Rs 10/crore). All are estimates and
# configurable via config["backtest"]; broker plans differ.
_COST_DEFAULTS: dict[str, float] = {
    "slippage_pts": 1.0,
    "spread_pts": 1.0,
    "brokerage_per_order": 20.0,
    "stt_sell_pct": 0.1,
    "exchange_pct": 0.035,
    "gst_pct": 18.0,
    "stamp_buy_pct": 0.003,
    "sebi_pct": 0.0001,
}


def _backtest_params(config: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Realistic-mode params from ``config["backtest"]`` (default ON)."""
    raw = (config or {}).get("backtest") if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    params: dict[str, Any] = {"realistic": bool(raw.get("realistic", True))}
    for key, default in _COST_DEFAULTS.items():
        try:
            params[key] = max(0.0, float(raw.get(key, default)))
        except (TypeError, ValueError):
            params[key] = default
    return params


def _fut_from_db(base: str, exchange: str, compact: str) -> Optional[dict[str, Any]]:
    symbol = f"{base}{compact}FUT"
    details = _lookup_option_in_db(symbol, exchange)
    if not details:
        return None
    try:
        lot_i = int(details.get("lotsize") or _LOT_FALLBACK.get(base, 1))
    except (TypeError, ValueError):
        lot_i = _LOT_FALLBACK.get(base, 1)
    return {
        "symbol": details["symbol"],
        "exchange": details["exchange"],
        "lotsize": lot_i,
        "expiry_compact": compact,
        "in_master": True,
    }


def _resolve_month_fut(
    hub: HistoryHub, base: str, exchange: str, year: int, month: int,
    start: date, end: date, interval: str,
    preferred: Optional[list[date]] = None,
) -> Optional[dict[str, Any]]:
    dates: list[date] = []
    for d in list(preferred or []) + _month_candidates(year, month):
        if d not in dates:
            dates.append(d)
    for d in dates:
        compact = _compact(d)
        fut = _fut_from_db(base, exchange, compact) or {
            "symbol": f"{base}{compact}FUT",
            "exchange": exchange,
            "lotsize": _LOT_FALLBACK.get(base, 1),
            "expiry_compact": compact,
            "in_master": False,
        }
        bars = _session_bars(
            hub.bars(fut["symbol"], fut["exchange"], interval, start, end)
        )
        if bars:
            fut["bars"] = bars
            fut["expiry_date"] = d.isoformat()
            return fut
    return None


def _options_in_master(base: str, exchange: str, compact: str) -> list[dict[str, Any]]:
    expiry_db = f"{compact[:2]}-{compact[2:5]}-{compact[5:]}".upper()
    rows = _run_query(
        "SELECT symbol, strike, instrumenttype, lotsize FROM symtoken "
        "WHERE symbol LIKE :pat AND exchange = :exch "
        "AND instrumenttype IN ('CE','PE') AND expiry = :exp",
        {"pat": f"{base}%", "exch": exchange, "exp": expiry_db},
    )
    out = []
    for symbol, strike, itype, lotsize in rows:
        try:
            k = float(strike)
        except (TypeError, ValueError):
            continue
        try:
            lot_i = int(lotsize or _LOT_FALLBACK.get(base, 1))
        except (TypeError, ValueError):
            lot_i = _LOT_FALLBACK.get(base, 1)
        out.append({
            "symbol": symbol, "strike": k,
            "option_type": str(itype).upper(),
            "lotsize": lot_i, "exchange": exchange,
        })
    return out


def _option_symbol(base: str, compact: str, strike: float, opt_type: str) -> str:
    return f"{base}{compact}{_format_strike(strike)}{opt_type}"


def _utc_iso(ts: float) -> str | None:
    try:
        return format_ist(datetime.fromtimestamp(float(ts), timezone.utc))
    except Exception:
        return None


@dataclass
class BacktestContext(IndicatorMixin):
    underlying: str
    underlying_exchange: str
    product: str
    mode: str
    hub: HistoryHub
    interval: str
    range_start: date
    range_end: date
    cash: float
    starting_cash: float
    fut: dict[str, Any]
    opt_exchange: str
    strike_step: int
    now_ts: float = 0.0
    net: dict[tuple[str, str], int] = field(default_factory=dict)
    avg_entry: dict[tuple[str, str], float] = field(default_factory=dict)
    trades: list[dict[str, Any]] = field(default_factory=list)
    skips: list[dict[str, Any]] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    equity: list[dict[str, Any]] = field(default_factory=list)
    open_trade: Optional[dict[str, Any]] = None
    peak_equity: float = 0.0
    max_dd: float = 0.0
    max_dd_pct: float = 0.0
    _bars: dict[str, dict[str, Any]] = field(default_factory=dict)
    _oi_universe: list[dict[str, Any]] = field(default_factory=list)
    _oi_cache: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    _listed_expiries: list[date] = field(default_factory=list)
    entry_start_hhmm: int = 930
    entry_cutoff_hhmm: int = 1430
    square_off_hhmm: int = 1500
    broker: Optional[str] = None
    auth_token: Optional[str] = None
    config: Optional[dict[str, Any]] = None
    fills: list[dict[str, Any]] = field(default_factory=list)
    # Realistic fills/charges (default ON; see module docstring). Legacy
    # gross mode: realistic=False reproduces pre-2026-12-21 gross results
    # except for the tick-timing/look-ahead fixes, which always apply.
    realistic: bool = True
    slippage_pts: float = _COST_DEFAULTS["slippage_pts"]
    spread_pts: float = _COST_DEFAULTS["spread_pts"]
    brokerage_per_order: float = _COST_DEFAULTS["brokerage_per_order"]
    stt_sell_pct: float = _COST_DEFAULTS["stt_sell_pct"]
    exchange_pct: float = _COST_DEFAULTS["exchange_pct"]
    gst_pct: float = _COST_DEFAULTS["gst_pct"]
    stamp_buy_pct: float = _COST_DEFAULTS["stamp_buy_pct"]
    sebi_pct: float = _COST_DEFAULTS["sebi_pct"]
    total_charges: float = 0.0
    signal_events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def fills_inline(self) -> bool:
        return True

    def fill_events(self) -> list[dict[str, Any]]:
        return list(self.fills)

    def pending_orders(self) -> list[dict[str, Any]]:
        return []

    def signal_event(
        self, kind: str, payload: Optional[dict[str, Any]] = None,
        message: Optional[str] = None,
    ) -> dict[str, Any]:
        """Record a strategy signal event (same call paper/live scripts make)."""
        event = {
            "kind": str(kind),
            "payload": dict(payload or {}),
            "message": message,
            "ts": int(self.now_ts),
            "ts_ist": _utc_iso(self.now_ts),
        }
        self.signal_events.append(event)
        return event

    # -- realistic fill model ---------------------------------------------
    def _adverse_price(self, action: str, raw_px: float) -> float:
        """Move a fill against the trader by slippage + half-spread.

        Rounded adversely to the 0.05 option tick, floored at one tick.
        Legacy gross mode returns the raw price unchanged.
        """
        px = float(raw_px)
        if not self.realistic or px <= 0:
            return px
        adverse = float(self.slippage_pts) + float(self.spread_pts) / 2.0
        if action == "BUY":
            px = math.ceil((px + adverse) / 0.05) * 0.05
        else:
            px = math.floor((px - adverse) / 0.05) * 0.05
        return round(max(0.05, px), 2)

    def _charges(self, action: str, price: float, qty: int) -> float:
        """Estimated all-in charges for one fill (0 in legacy gross mode)."""
        if not self.realistic or qty <= 0 or price <= 0:
            return 0.0
        turnover = float(price) * int(qty)
        brokerage = float(self.brokerage_per_order)
        exchange = turnover * float(self.exchange_pct) / 100.0
        sebi = turnover * float(self.sebi_pct) / 100.0
        gst = (brokerage + exchange + sebi) * float(self.gst_pct) / 100.0
        stt = turnover * float(self.stt_sell_pct) / 100.0 if action == "SELL" else 0.0
        stamp = turnover * float(self.stamp_buy_pct) / 100.0 if action == "BUY" else 0.0
        return round(brokerage + exchange + sebi + gst + stt + stamp, 2)

    @property
    def entry_hhmm(self) -> int:
        return self.entry_start_hhmm

    @property
    def exit_hhmm(self) -> int:
        return self.square_off_hhmm

    def log(self, message: str) -> None:
        msg = str(message)
        if msg.startswith("bar close"):
            return
        self.logs.append(msg)
        if len(self.logs) > 400:
            self.logs = self.logs[-400:]

    def subscribe(self, symbol: str, exchange: str) -> None:
        return

    def futures(self, expiry: str = "current_month") -> Optional[dict[str, Any]]:
        return {
            "symbol": self.fut["symbol"],
            "exchange": self.fut["exchange"],
            "lotsize": self.fut["lotsize"],
            "expiry": self.fut.get("expiry_compact"),
            "expiry_compact": self.fut.get("expiry_compact"),
            "expiry_rank": expiry,
        }

    def now_ist(self) -> dict[str, Any]:
        return python_market.ist_clock(self.now_ts)

    def ltp(self, symbol: str, exchange: str) -> float | None:
        return self._last_close(symbol, exchange, self.interval, self.now_ts)

    def candles(
        self, symbol: str, exchange: str, interval: str = "5m", days: int = 5,
    ) -> list[dict[str, Any]]:
        """Fully closed session bars as of ``now_ts`` (warmup included).

        A bar is visible only once it has closed
        (``open_ts + interval <= now_ts``); the still-forming bar and any
        future bar are never returned. ``days`` is advisory — the hub range
        (which starts before the replay window for warmup) bounds the data.
        """
        rows = [
            b for b in self.hub.bars(symbol, exchange, interval, self.range_start, self.range_end)
            if _bar_closed_by(b, interval, self.now_ts)
        ]
        closed = _session_bars(rows)[-python_market._MAX_CLOSED_BARS:]
        state = self._bars.setdefault(
            self._bar_key(symbol, exchange, interval),
            {"closed": [], "forming": None},
        )
        state["closed"] = list(closed)
        return list(closed)

    def closed_bars(self, symbol: str, exchange: str, interval: str = "5m") -> list[dict[str, Any]]:
        state = self._bars.get(self._bar_key(symbol, exchange, interval))
        return list((state or {}).get("closed") or [])

    def on_bar(self, tick: dict[str, Any], interval: str = "5m") -> Optional[dict[str, Any]]:
        """Feed one replay tick; return the bar it closed, if any.

        Replay ticks are stamped at the bar close, so a tick exactly on a
        bar boundary closes the bar that ends there. The forming bar is a
        tick-only placeholder — the real OHLC is substituted from history
        only at the moment the bar closes, so no future OHLC is ever held
        in (or leaked through) the forming slot.
        """
        symbol = str(tick.get("symbol") or "")
        exchange = str(tick.get("exchange") or "")
        if not symbol or not exchange:
            return None
        minutes = python_market.interval_minutes(interval)
        span = minutes * 60
        try:
            ts_f = float(tick["timestamp"]) if tick.get("timestamp") is not None else self.now_ts
        except (TypeError, ValueError):
            ts_f = self.now_ts
        open_ts = python_market.bar_open_ts(ts_f, minutes)
        # Tick stamped exactly at a close belongs to the bar ending there.
        eff_open = open_ts - span if ts_f == open_ts and ts_f > 0 else open_ts
        key = self._bar_key(symbol, exchange, interval)
        state = self._bars.setdefault(key, {"closed": [], "forming": None})
        forming = state.get("forming")
        if forming is None:
            forming = self._tick_bar(eff_open, tick)
            state["forming"] = forming
        if int(forming["open_ts"]) > eff_open:
            return None
        if int(forming["open_ts"]) < eff_open and self._preloaded_bar(
            symbol, exchange, interval, int(forming["open_ts"]),
        ) is None:
            # Placeholder for a bar that never traded (e.g. the 15:30 slot
            # after the last session bar) — discard it across the gap
            # instead of reporting it as a closed bar next session.
            forming = self._tick_bar(eff_open, tick)
            state["forming"] = forming
        if int(forming["open_ts"]) == eff_open and ts_f < eff_open + span:
            return None  # still forming
        # Close the forming bar with its real OHLC (known only now).
        closed = self._preloaded_bar(
            symbol, exchange, interval, int(forming["open_ts"]),
        ) or dict(forming)
        already = state["closed"] and int(state["closed"][-1]["open_ts"]) == int(closed["open_ts"])
        if not already:
            state["closed"].append(closed)
            if len(state["closed"]) > python_market._MAX_CLOSED_BARS:
                state["closed"] = state["closed"][-python_market._MAX_CLOSED_BARS:]
        next_open = int(closed["open_ts"]) + span
        state["forming"] = self._tick_bar(next_open, tick)
        return closed

    def intrabar_exit(
        self, symbol: str, exchange: str,
        sl_price: float | None = None, target_price: float | None = None,
        direction: str = "long", interval: str | None = None,
    ) -> Optional[str]:
        """Pessimistic SL/target check on the last fully closed bar.

        Returns ``"sl"`` when both levels are inside that bar (see
        ``resolve_intrabar``). The engine cannot know a strategy's SL/target
        on its own; scripts that want this ordering call this helper (or
        apply SL-before-target themselves, as the 9-21 script does).
        """
        bar = self.bar_asof(symbol, exchange, interval)
        if bar is None:
            return None
        return resolve_intrabar(bar, sl_price, target_price, direction)

    def _itm_candidates(
        self, opt_type: str, expiry: str, strike_count: int,
    ) -> Optional[tuple[list[dict[str, Any]], str, float, float]]:
        """Strictly-ITM rows for the requested expiry rank, nearest strike first."""
        fut_px = self._last_close(
            self.fut["symbol"], self.fut["exchange"], self.interval, self.now_ts,
        )
        if fut_px is None or fut_px <= 0:
            self._skip("no_futures_price", "cannot pick a strike without a futures print")
            return None
        atm = round(fut_px / self.strike_step) * self.strike_step
        compact = _resolve_option_compact(
            expiry,
            _ist_date(self.now_ts),
            self._listed_expiries,
            self.fut.get("expiry_compact") or "",
            self.underlying,
        )
        max_itm = self.strike_step * max(15, int(strike_count or 40))
        universe = self._universe_for(compact)
        wanted: list[dict[str, Any]] = []
        if universe:
            for row in universe:
                if row["option_type"] != opt_type:
                    continue
                if not python_market.is_itm(opt_type, row["strike"], fut_px):
                    continue
                if abs(float(row["strike"]) - fut_px) > max_itm:
                    continue
                wanted.append(row)
        else:
            lot = int(self.fut.get("lotsize") or _LOT_FALLBACK.get(self.underlying, 1))
            for i in range(1, int(strike_count) + 1):
                strike = (
                    atm - i * self.strike_step
                    if opt_type == "CE"
                    else atm + i * self.strike_step
                )
                if strike <= 0:
                    continue
                if not python_market.is_itm(opt_type, strike, fut_px):
                    continue
                wanted.append({
                    "symbol": _option_symbol(self.underlying, compact, strike, opt_type),
                    "strike": strike, "option_type": opt_type,
                    "lotsize": lot, "exchange": self.opt_exchange,
                })
        if not wanted:
            self._skip(
                "no_itm_strikes",
                f"no ITM {opt_type} strikes vs futures {fut_px:.2f} "
                f"(ATM {atm}, expiry {compact})",
            )
            return None
        wanted.sort(key=lambda r: abs(float(r["strike"]) - fut_px))
        return wanted, compact, atm, fut_px

    def _prev_session_oi(self, row: dict[str, Any], signal_day: date) -> Optional[int]:
        for b in reversed(
            self.hub.bars(
                row["symbol"], row["exchange"], "D", self.range_start, self.range_end,
            )
        ):
            if _ist_date(b["open_ts"]) < signal_day:
                return int(b.get("oi") or 0)
        return None

    def nearest_itm(
        self, option_type: str, expiry: str = "current_month", strike_count: int = 40,
    ) -> Optional[dict[str, Any]]:
        """Closest strictly-ITM strike to the futures print that has a premium."""
        opt_type = (option_type or "CE").upper()
        found = self._itm_candidates(opt_type, expiry, strike_count)
        if found is None:
            return None
        wanted, compact, atm, fut_px = found
        signal_day = _ist_date(self.now_ts)
        for row in wanted:
            ltp = self._last_close(
                row["symbol"], row["exchange"], self.interval, self.now_ts,
            )
            if not ltp or float(ltp) <= 0:
                continue
            return {
                **row, "oi": self._prev_session_oi(row, signal_day) or 0, "ltp": ltp,
                "expiry": compact, "atm_strike": atm, "spot": fut_px,
                "moneyness": "ITM", "oi_asof": "previous_session",
                "selection": "nearest_itm",
            }
        self._skip(
            "no_option_premium",
            f"no ITM {opt_type} strike for {compact} has a close at or before the signal bar",
        )
        return None

    def highest_oi(
        self, option_type: str, expiry: str = "current_month", strike_count: int = 40,
    ) -> Optional[dict[str, Any]]:
        """Strictly-ITM strike with the largest previous-session open interest."""
        opt_type = (option_type or "CE").upper()
        found = self._itm_candidates(opt_type, expiry, strike_count)
        if found is None:
            return None
        wanted, compact, atm, fut_px = found
        signal_day = _ist_date(self.now_ts)
        best: Optional[dict[str, Any]] = None
        best_oi = -1
        had_any_oi = False
        for row in wanted:
            oi_val = self._prev_session_oi(row, signal_day)
            if oi_val is None:
                continue
            had_any_oi = True
            if oi_val <= best_oi:
                continue
            best_oi = oi_val
            best = {
                **row, "oi": oi_val,
                "ltp": self._last_close(
                    row["symbol"], row["exchange"], self.interval, self.now_ts,
                ),
                "expiry": compact, "atm_strike": atm, "spot": fut_px,
                "moneyness": "ITM", "oi_asof": "previous_session",
                "selection": "highest_oi",
            }
        if not had_any_oi:
            self._skip(
                "no_historical_oi",
                f"no previous-session OI for ITM {opt_type} vs futures {fut_px:.2f} ({compact})",
            )
            return None
        if best is None or best_oi <= 0:
            self._skip(
                "zero_oi",
                f"previous-session OI was 0 for every ITM {opt_type} vs futures {fut_px:.2f}",
            )
            return None
        if not best.get("ltp") or float(best["ltp"]) <= 0:
            self._skip(
                "no_option_premium",
                f"{best['symbol']} has no close at or before the signal bar",
            )
            return None
        return best

    def atm(
        self, option_type: str, expiry: str = "current_week",
        strike_count: int = 40,
    ) -> Optional[dict[str, Any]]:
        """ATM CE/PE for the expiry rank, struck off the spot close.

        Reference price is the last fully closed spot close
        (``underlying``/``underlying_exchange``) at signal time; if spot
        history is unavailable the futures close is used and
        ``ref_basis`` says so. Returns None (with a recorded skip) when no
        reference price or no premium for the ATM contract exists.
        """
        opt_type = (option_type or "CE").upper()
        ref = self._last_close(
            self.underlying, self.underlying_exchange, self.interval, self.now_ts,
        )
        basis = "spot"
        if ref is None or ref <= 0:
            ref = self._last_close(
                self.fut["symbol"], self.fut["exchange"], self.interval, self.now_ts,
            )
            basis = "futures"
        if ref is None or ref <= 0:
            self._skip("no_reference_price", "cannot pick ATM strike without a spot/futures print")
            return None
        strike = float(round(ref / self.strike_step) * self.strike_step)
        compact = _resolve_option_compact(
            expiry, _ist_date(self.now_ts), self._listed_expiries,
            self.fut.get("expiry_compact") or "", self.underlying,
        )
        row: Optional[dict[str, Any]] = None
        for cand in self._universe_for(compact):
            if cand["option_type"] == opt_type and float(cand["strike"]) == strike:
                row = dict(cand)
                break
        if row is None:
            row = {
                "symbol": _option_symbol(self.underlying, compact, strike, opt_type),
                "strike": strike, "option_type": opt_type,
                "lotsize": int(self.fut.get("lotsize") or _LOT_FALLBACK.get(self.underlying, 1)),
                "exchange": self.opt_exchange,
            }
        ltp = self._last_close(row["symbol"], row["exchange"], self.interval, self.now_ts)
        if not ltp or float(ltp) <= 0:
            self._skip(
                "no_option_premium",
                f"ATM {opt_type} {row['symbol']} has no close at or before the signal bar",
            )
            return None
        exp_date = _parse_expiry_date(compact)
        return {
            **row, "ltp": ltp,
            "oi": self._prev_session_oi(row, _ist_date(self.now_ts)) or 0,
            "expiry": compact,
            "expiry_date": exp_date.isoformat() if exp_date else None,
            "atm_strike": strike, "spot": ref, "ref_price": ref,
            "ref_basis": basis, "moneyness": "ATM", "selection": "atm",
        }

    def available_cash(self) -> float:
        return max(0.0, float(self.cash))

    def size_lots(self, premium: float, lotsize: int, fraction: float = 0.8) -> dict[str, Any]:
        # Realistic mode sizes on the expected all-in cost per unit
        # (premium + adverse slippage/spread + buy charges) so the fill
        # does not breach the capital fraction or fail on cash.
        effective = float(premium or 0)
        if self.realistic and effective > 0:
            lot = max(1, int(lotsize or 1))
            effective = (
                self._adverse_price("BUY", effective)
                + self._charges("BUY", effective, lot) / lot
            )
        sized = python_market.size_lots(
            available=self.available_cash(), premium=effective,
            lotsize=lotsize, fraction=fraction,
        )
        sized["premium"] = float(premium or 0)
        sized["effective_premium"] = round(effective, 2)
        return sized

    def position(self, symbol: str | None = None, exchange: str | None = None) -> Any:
        if symbol is None:
            return {f"{e}:{s}": q for (e, s), q in self.net.items() if q}
        if not exchange:
            return 0
        return int(self.net.get((str(exchange).upper(), str(symbol).upper()), 0))

    def buy(self, symbol: str, exchange: str, qty: int, product: str | None = None) -> None:
        hhmm = self._hhmm()
        if hhmm < self.entry_start_hhmm or hhmm > self.entry_cutoff_hhmm:
            clock = self.now_ist()
            self._skip(
                "outside_entry_window",
                "BUY %s skipped — %s IST outside %s-%s"
                % (
                    symbol, clock["time"],
                    _fmt_hhmm(self.entry_start_hhmm),
                    _fmt_hhmm(self.entry_cutoff_hhmm),
                ),
            )
            return
        self._fill("BUY", symbol, exchange, int(qty))

    def sell(self, symbol: str, exchange: str, qty: int, product: str | None = None) -> None:
        self._fill("SELL", symbol, exchange, int(qty))

    def flatten(self, reason: str = "flatten", price: float | None = None) -> None:
        for (exch, sym), qty in list(self.net.items()):
            if qty == 0:
                continue
            self._fill(
                "SELL" if qty > 0 else "BUY",
                sym, exch, abs(qty),
                price=price,
                reason=reason,
            )

    def avg_price(self, symbol: str, exchange: str) -> float | None:
        px = self.avg_entry.get((str(exchange).upper(), str(symbol).upper()))
        return float(px) if px else None

    def bar_asof(
        self, symbol: str, exchange: str, interval: str | None = None,
    ) -> Optional[dict[str, Any]]:
        """Last fully closed bar of ``symbol`` as of now. No look-ahead."""
        iv = interval or self.interval
        last = None
        for b in self.hub.bars(symbol, exchange, iv, self.range_start, self.range_end):
            if _bar_closed_by(b, iv, self.now_ts):
                last = b
            else:
                break
        return dict(last) if last else None

    def _hhmm(self, ts: float | None = None) -> int:
        return int(python_market.ist_clock(self.now_ts if ts is None else ts)["hhmm"])

    def square_off_session(self) -> None:
        """Flatten every open lot at the configured square-off time (15:00 IST)."""
        if not any(q for q in self.net.values() if q):
            return
        self.log(
            "SQUARE OFF at %s IST - flatten orders and positions"
            % self.now_ist()["time"]
        )
        self.flatten()

    def _universe_for(self, compact: str) -> list[dict[str, Any]]:
        if compact not in self._oi_cache:
            self._oi_cache[compact] = _options_in_master(
                self.underlying, self.opt_exchange, compact,
            )
        return self._oi_cache[compact]

    def expire_open_options(self, session_end: bool = False) -> None:
        """Flatten lots whose option expiry is already over, or ending today."""
        bar_day = _ist_date(self.now_ts)
        for (_exch, sym), qty in list(self.net.items()):
            if not qty:
                continue
            exp = _option_expiry_from_symbol(sym)
            if exp is None:
                continue
            if bar_day > exp or (session_end and bar_day >= exp):
                self.force_expiry_close("option expiry")
                return

    def force_expiry_close(self, reason: str) -> None:
        fut_px = self._last_close(
            self.fut["symbol"], self.fut["exchange"], self.interval, self.now_ts,
        )
        for (exch, sym), qty in list(self.net.items()):
            if qty == 0:
                continue
            action = "SELL" if qty > 0 else "BUY"
            if self._next_open_bar(sym, exch, self.now_ts) is not None:
                # Normal next-open fill (adverse price + charges apply).
                self._fill(action, sym, exch, abs(qty), reason=reason)
                continue
            # Settlement fallback: last closed close, else intrinsic vs
            # futures. No slippage/spread on a cash settlement, but
            # charges still apply (STT estimate on the settled value).
            px = self._last_close(sym, exch, self.interval, self.now_ts)
            used = reason + " (last close)"
            if px is None and fut_px is not None:
                px = self._intrinsic(sym, fut_px)
                used = reason + " (intrinsic vs futures close)"
            if px is None:
                self._skip(
                    "unresolved_expiry",
                    f"{sym} still open at expiry with no price — this lot's P&L is omitted",
                )
                self.net[(exch, sym)] = 0
                continue
            self._fill(action, sym, exch, abs(qty), price=px, reason=used, settlement=True)

    def mark_equity(self) -> None:
        mtm = 0.0
        for (exch, sym), qty in self.net.items():
            if not qty:
                continue
            ltp = self._last_close(sym, exch, self.interval, self.now_ts)
            if ltp is not None:
                mtm += qty * ltp
        equity = self.cash + mtm
        self.peak_equity = max(self.peak_equity, equity)
        dd = self.peak_equity - equity
        self.max_dd = max(self.max_dd, dd)
        if self.peak_equity > 0:
            self.max_dd_pct = max(self.max_dd_pct, dd / self.peak_equity * 100.0)
        self.equity.append({
            "time": int(self.now_ts),
            "equity": round(equity, 2),
            "cash": round(self.cash, 2),
            "mtm": round(mtm, 2),
        })

    def _fill(
        self, action: str, symbol: str, exchange: str, qty: int,
        price: float | None = None, reason: str = "signal",
        settlement: bool = False,
    ) -> None:
        """Execute a simulated fill.

        Timing: without an explicit ``price`` the fill is the first option
        bar open at/after ``now_ts`` in the same session — a signal made on
        a bar close therefore fills at the next bar's open, never at the
        signal bar's close/open. An explicit ``price`` (stop-loss level or
        expiry settlement) fills at ``now_ts``; realistic mode still moves
        it adversely unless ``settlement`` (cash-settled expiry).
        Charges are deducted from cash on every fill in realistic mode.
        """
        if qty <= 0:
            return
        symbol, exchange = symbol.upper(), exchange.upper()
        raw_px, fill_ts = price, self.now_ts
        if raw_px is None:
            nxt = self._next_open_bar(symbol, exchange, self.now_ts)
            if nxt is not None:
                raw_px, fill_ts = nxt
            elif reason != "signal":
                # Forced exit with no later bar this session: fill at the
                # last closed close rather than carrying overnight.
                last = self._last_close(symbol, exchange, self.interval, self.now_ts)
                if last:
                    raw_px, fill_ts = last, self.now_ts
                    reason = reason + " (last close, no next bar)"
            if raw_px is None:
                self._skip(
                    "no_next_bar",
                    f"{action} {qty} {symbol} skipped — no next {self.interval} open after the signal",
                )
                return
        if action == "BUY" and reason == "signal":
            fill_hhmm = self._hhmm(float(fill_ts))
            if fill_hhmm < self.entry_start_hhmm or fill_hhmm > self.entry_cutoff_hhmm:
                self._skip(
                    "outside_entry_window",
                    "BUY %s skipped — fill %s IST is outside %s-%s"
                    % (
                        symbol,
                        python_market.ist_clock(float(fill_ts))["time"],
                        _fmt_hhmm(self.entry_start_hhmm),
                        _fmt_hhmm(self.entry_cutoff_hhmm),
                    ),
                )
                return
        fill_px = float(raw_px) if settlement else self._adverse_price(action, float(raw_px))
        charges = self._charges(action, fill_px, qty)
        key = (exchange, symbol)
        prev = self.net.get(key, 0)
        avg = self.avg_entry.get(key, fill_px)
        opened = dict(self.open_trade or {})
        if opened.get("symbol") != symbol:
            opened = {}
        entry_charges_total = float(opened.get("entry_charges") or 0.0)

        closing = 0
        gross_pnl = 0.0
        if prev > 0 and action == "SELL":
            closing = min(qty, prev)
            gross_pnl = (fill_px - avg) * closing
        elif prev < 0 and action == "BUY":
            closing = min(qty, -prev)
            gross_pnl = (avg - fill_px) * closing

        if action == "BUY":
            cost = fill_px * qty + charges
            if self.cash + 1e-9 < cost:
                self._skip(
                    "insufficient_cash",
                    f"BUY {qty} {symbol} @ {fill_px:.2f} needs Rs {cost:.2f} "
                    f"(incl. charges Rs {charges:.2f}), cash {self.cash:.2f}",
                )
                return
            self.cash -= cost
            new_net = prev + qty
        else:
            self.cash += fill_px * qty - charges
            new_net = prev - qty
        self.total_charges = round(self.total_charges + charges, 2)
        self.net[key] = new_net
        self._record_fill(action, symbol, exchange, qty, fill_px, fill_ts,
                          charges=charges, raw_price=float(raw_px))

        alloc_entry_charges = 0.0
        if closing:
            alloc_entry_charges = (
                entry_charges_total * closing / abs(prev) if prev else 0.0
            )
            alloc_exit_charges = charges * closing / qty
            net_pnl = gross_pnl - alloc_entry_charges - alloc_exit_charges
            entry_ts = opened.get("entry_ts") or int(fill_ts)
            self.trades.append({
                "symbol": symbol, "exchange": exchange, "qty": closing,
                "entry_price": round(avg, 2), "exit_price": round(fill_px, 2),
                "pnl": round(net_pnl, 2),
                "gross_pnl": round(gross_pnl, 2),
                "charges": round(alloc_entry_charges + alloc_exit_charges, 2),
                "entry_charges": round(alloc_entry_charges, 2),
                "exit_charges": round(alloc_exit_charges, 2),
                "pnl_pct": round(
                    (net_pnl / (avg * closing) * 100.0) if avg and closing else 0.0, 3,
                ),
                "entry_ts": entry_ts, "exit_ts": int(fill_ts),
                "entry_ist": _utc_iso(float(entry_ts)),
                "exit_ist": _utc_iso(float(fill_ts)),
                "hold_minutes": round((int(fill_ts) - int(entry_ts)) / 60.0, 1),
                "exit_reason": reason,
            })
            self.log("fill %s %s x%s @ %.2f  gross=%.2f charges=%.2f net=%.2f  cash=%.2f" % (
                action, symbol, closing, fill_px, gross_pnl,
                alloc_entry_charges + alloc_exit_charges, net_pnl, self.cash,
            ))

        opening = qty - closing
        if new_net == 0:
            self.avg_entry.pop(key, None)
            self.open_trade = None
        elif opening == 0:
            # Partial close; remainder keeps its avg/entry charges.
            if self.open_trade is not None and opened:
                self.open_trade["qty"] = new_net
                self.open_trade["entry_charges"] = round(
                    entry_charges_total - alloc_entry_charges, 2,
                )
        elif prev == 0 or closing == abs(prev):
            # Fresh position (or a flip through zero).
            self.avg_entry[key] = fill_px
            self.open_trade = {
                "symbol": symbol, "exchange": exchange, "qty": new_net,
                "entry_price": fill_px, "entry_ts": int(fill_ts),
                "entry_charges": round(charges * opening / qty, 2),
            }
            self.log("fill %s %s x%s @ %.2f (raw %.2f, charges Rs %.2f) cash=%.2f" % (
                action, symbol, opening, fill_px, float(raw_px), charges, self.cash,
            ))
        else:
            # Adding to an existing same-direction position.
            new_avg = (avg * abs(prev) + fill_px * qty) / abs(new_net)
            self.avg_entry[key] = new_avg
            if self.open_trade is not None and opened:
                self.open_trade["qty"] = new_net
                self.open_trade["entry_price"] = new_avg
                self.open_trade["entry_charges"] = round(
                    entry_charges_total + charges, 2,
                )
            else:
                self.open_trade = {
                    "symbol": symbol, "exchange": exchange, "qty": new_net,
                    "entry_price": new_avg, "entry_ts": int(fill_ts),
                    "entry_charges": round(charges, 2),
                }
            self.log("fill %s %s x%s @ %.2f (raw %.2f, charges Rs %.2f) cash=%.2f" % (
                action, symbol, qty, fill_px, float(raw_px), charges, self.cash,
            ))

    def _record_fill(
        self, action: str, symbol: str, exchange: str, qty: int, price: float,
        ts: float, charges: float = 0.0, raw_price: float | None = None,
    ) -> None:
        self.fills.append({
            "id": "%s-%s-%d" % (action, symbol, len(self.fills) + 1),
            "order_id": None,
            "trade_id": None,
            "symbol": symbol,
            "exchange": exchange,
            "side": action,
            "quantity": int(qty),
            "fill_price": float(price),
            "raw_price": float(raw_price) if raw_price is not None else float(price),
            "charges": round(float(charges), 2),
            "timestamp": ts,
            "status": "complete",
        })

    def _skip(self, reason: str, message: str) -> None:
        self.skips.append({
            "ts": int(self.now_ts), "ts_ist": _utc_iso(self.now_ts),
            "reason": reason, "message": message,
        })
        self.log("skip: " + message)

    def _bar_key(self, symbol: str, exchange: str, interval: str) -> str:
        return f"{exchange.upper()}:{symbol.upper()}:{interval}"

    def _preloaded_bar(
        self, symbol: str, exchange: str, interval: str, open_ts: int,
    ) -> Optional[dict[str, Any]]:
        for b in self.hub.bars(symbol, exchange, interval, self.range_start, self.range_end):
            if int(b["open_ts"]) == int(open_ts):
                return dict(b)
        return None

    def _tick_bar(self, open_ts: int, tick: dict[str, Any]) -> dict[str, Any]:
        try:
            px = float(tick.get("ltp"))
        except (TypeError, ValueError):
            px = 0.0
        try:
            volume = int(float(tick.get("volume") or 0))
        except (TypeError, ValueError):
            volume = 0
        return {
            "timestamp": open_ts, "open_ts": open_ts,
            "open": px, "high": px, "low": px, "close": px,
            "volume": volume,
        }

    def _last_close(
        self, symbol: str, exchange: str, interval: str, asof: float,
    ) -> Optional[float]:
        """Close of the last bar fully closed by ``asof`` (no look-ahead)."""
        last = None
        for b in self.hub.bars(symbol, exchange, interval, self.range_start, self.range_end):
            if _bar_closed_by(b, interval, asof):
                last = b["close"]
            else:
                break
        return float(last) if last is not None else None

    def _next_open_bar(
        self, symbol: str, exchange: str, after_ts: float,
    ) -> Optional[tuple[float, int]]:
        """First bar open at/after ``after_ts`` in the same IST session.

        A signal stamped at a bar close (= next bar's open) fills at that
        next open. Fills never jump to the next session: an order placed
        after the last bar of the day has no fill that day.
        """
        day = _ist_date(after_ts)
        for b in self.hub.bars(symbol, exchange, self.interval, self.range_start, self.range_end):
            if b["open_ts"] >= after_ts and b["open"] > 0:
                if _ist_date(b["open_ts"]) != day:
                    return None
                return float(b["open"]), int(b["open_ts"])
        return None

    def _next_open(self, symbol: str, exchange: str, after_ts: float) -> Optional[float]:
        pair = self._next_open_bar(symbol, exchange, after_ts)
        return pair[0] if pair else None

    def _intrinsic(self, symbol: str, fut_px: float) -> Optional[float]:
        s = symbol.upper()
        if s.endswith("CE"):
            body, kind = s[:-2], "CE"
        elif s.endswith("PE"):
            body, kind = s[:-2], "PE"
        else:
            return None
        digits = ""
        for ch in reversed(body):
            if ch.isdigit():
                digits = ch + digits
            else:
                break
        if not digits:
            return None
        strike = float(digits)
        return max(0.0, fut_px - strike) if kind == "CE" else max(0.0, strike - fut_px)


def _methodology(
    interval: str,
    months: int,
    starting_cash: float,
    entry_start_hhmm: int = 930,
    entry_cutoff_hhmm: int = 1430,
    square_off_hhmm: int = 1500,
    params: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    params = params or _backtest_params(None)
    realistic = bool(params.get("realistic", True))
    if realistic:
        costs = (
            "Net P&L. Each fill is moved adversely by "
            f"{params['slippage_pts']} pt slippage + half of a "
            f"{params['spread_pts']} pt spread (0.05 tick), and charges are "
            "deducted from cash: brokerage Rs "
            f"{params['brokerage_per_order']}/order, STT "
            f"{params['stt_sell_pct']}% of sell premium, exchange "
            f"{params['exchange_pct']}%, GST {params['gst_pct']}% on "
            "brokerage+exchange+SEBI, stamp "
            f"{params['stamp_buy_pct']}% buy side, SEBI {params['sebi_pct']}%. "
            "Estimates — configurable via config['backtest']."
        )
    else:
        costs = (
            "Legacy gross mode (realistic=False): no brokerage, STT, GST, "
            "spread, or slippage. Not comparable with realistic results."
        )
    return {
        "interval": interval,
        "months": months,
        "starting_cash": starting_cash,
        "realistic": realistic,
        "cost_params": {k: params[k] for k in _COST_DEFAULTS},
        "fill": (
            f"MARKET filled at the first {interval} open at/after the signal "
            "timestamp, same session only — a signal on a bar close fills at "
            "the next bar's open. No fill if that bar is missing (forced "
            "flatten/expiry falls back to the last closed close). An explicit "
            "price= (stop level) fills at that price moved adversely in "
            "realistic mode; expiry settlement has no slippage/spread."
        ),
        "signal": (
            "The uploaded Strategy class is run as-is (same script as "
            "paper/live). Replay ticks are stamped at the bar close with "
            "ltp=close; spot index ticks are replayed alongside futures "
            "ticks when spot history exists. A bar is actionable only "
            "after it closes."
        ),
        "oi": (
            "ctx.nearest_itm()/ctx.highest_oi() are strictly ITM vs the "
            "futures print (highest_oi uses previous-session OI); "
            "ctx.atm() strikes ATM off the last closed spot close (futures "
            "close if spot history is missing; basis recorded). "
            "current_week = this Tuesday's weekly."
        ),
        "costs": costs,
        "session": (
            f"No new entries before {_fmt_hhmm(entry_start_hhmm)} IST or after "
            f"{_fmt_hhmm(entry_cutoff_hhmm)} IST. Open lots are flattened at "
            f"{_fmt_hhmm(square_off_hhmm)} IST. Nothing is carried overnight."
        ),
        "expiry": (
            "Open lots flatten at that option's expiry. NIFTY weeklies use the "
            "Tuesday ladder. BANKNIFTY, FINNIFTY, MIDCPNIFTY, and BANKEX use the "
            "monthly expiry only. Fill is the next open, else the last close, "
            "else intrinsic vs futures."
        ),
        "look_ahead": (
            "candles()/ltp()/bar_asof() expose only bars fully closed by "
            "now_ts; fills never use a bar from before the signal close or "
            "from a later session."
        ),
        "limits": [
            "One tick per bar at the close: intrabar path is unknown; "
            "SL-before-target (pessimistic) is the assumed ordering.",
            "No partial fills, queue position, or depth; the whole qty "
            "fills at one adverse price.",
            "Historical lot-size changes are not modelled; the current "
            "symbol-master lotsize (fallback NIFTY 65) is used throughout.",
            "Short-option margin is not modelled; buys are cash-checked.",
            "Strategy state resets at each monthly futures segment; open "
            "lots are flattened at segment end.",
            "Charge rates are estimates and may differ from the broker's "
            "actual contract note.",
        ],
    }


def _summarize(ctx: BacktestContext) -> dict[str, Any]:
    closed = list(ctx.trades)
    wins = [t for t in closed if t["pnl"] > 1e-8]
    losses = [t for t in closed if t["pnl"] < -1e-8]
    scratches = [t for t in closed if abs(t["pnl"]) <= 1e-8]
    gross_profit = sum(t["pnl"] for t in wins)
    gross_loss = sum(t["pnl"] for t in losses)
    ending = ctx.cash
    for (exch, sym), qty in ctx.net.items():
        if qty:
            ltp = ctx._last_close(sym, exch, ctx.interval, ctx.now_ts)
            if ltp is not None:
                ending += qty * ltp
    pf = None
    if gross_loss < -1e-8:
        pf = gross_profit / abs(gross_loss)
    win_rate = (len(wins) / len(closed) * 100.0) if closed else None
    skip_counts: dict[str, int] = {}
    for s in ctx.skips:
        skip_counts[s["reason"]] = skip_counts.get(s["reason"], 0) + 1
    return {
        "starting_cash": round(ctx.starting_cash, 2),
        "ending_equity": round(ending, 2),
        "net_pnl": round(ending - ctx.starting_cash, 2),
        "return_pct": round(
            (ending - ctx.starting_cash) / ctx.starting_cash * 100.0, 3,
        ) if ctx.starting_cash else 0.0,
        "closed_trades": len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "scratches": len(scratches),
        "win_rate_pct": round(win_rate, 2) if win_rate is not None else None,
        "avg_win": round(sum(t["pnl"] for t in wins) / len(wins), 2) if wins else None,
        "avg_loss": round(sum(t["pnl"] for t in losses) / len(losses), 2) if losses else None,
        "profit_factor": round(pf, 3) if pf is not None else None,
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "max_drawdown": round(ctx.max_dd, 2),
        "max_drawdown_pct": round(ctx.max_dd_pct, 2),
        "skipped": len(ctx.skips),
        "skip_counts": skip_counts,
        "history_fetches": ctx.hub.fetches,
        "realistic": bool(ctx.realistic),
        "total_charges": round(ctx.total_charges, 2),
        "gross_pnl_trades": round(sum(t.get("gross_pnl", t["pnl"]) for t in closed), 2),
        "net_pnl_trades": round(sum(t["pnl"] for t in closed), 2),
    }


def _downsample_equity(points: list[dict[str, Any]], max_pts: int = 800) -> list[dict[str, Any]]:
    if len(points) <= max_pts:
        return points
    step = max(1, len(points) // max_pts)
    trimmed = points[::step]
    if trimmed[-1] is not points[-1]:
        trimmed.append(points[-1])
    return trimmed


def run_backtest(
    *,
    source: str,
    underlying: str,
    underlying_exchange: str,
    product: str,
    months: int,
    starting_cash: float,
    auth_token: str,
    broker: str,
    config: Optional[dict[str, Any]],
    entry_time: Optional[Any] = None,
    exit_time: Optional[Any] = None,
    on_progress: Optional[Any] = None,
    backtest_config: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    def _progress(phase: str, pct: float) -> None:
        if on_progress is None:
            return
        try:
            on_progress(phase, pct)
        except Exception:
            logger.debug("backtest progress callback failed", exc_info=True)

    python_runner.validate_source(source)
    cls = python_runner._compile_strategy_class(source)
    meta = python_runner.parse_script_meta(source)
    entry_cfg = python_runner.hhmm_from_time(entry_time)
    if entry_cfg is not None:
        meta["entry_start_hhmm"] = entry_cfg
    exit_cfg = python_runner.hhmm_from_time(exit_time)
    if exit_cfg is not None:
        meta["square_off_hhmm"] = exit_cfg
        meta["entry_cutoff_hhmm"] = min(meta["entry_cutoff_hhmm"], exit_cfg)
    interval = meta["interval"]
    hist_interval = "D" if interval.lower() in ("d", "1d") else interval
    # Realistic mode default ON; config["backtest"] or the explicit
    # backtest_config kwarg (which wins) can tune/disable it.
    merged_config = dict(config or {})
    if isinstance(backtest_config, dict):
        merged_config["backtest"] = {
            **(merged_config.get("backtest") or {}), **backtest_config,
        }
    bt_params = _backtest_params(merged_config)

    today = datetime.now(IST).date()
    window_end = today
    window_start = _shift_month(today.replace(day=1), -int(months))
    warmup_start = window_start - timedelta(days=10)
    base = underlying.strip().upper()
    opt_exch = python_market.fut_exchange(underlying_exchange)
    step = _STRIKE_STEP.get(base, 50)
    hub = HistoryHub(auth_token=auth_token, broker=broker, config=config)
    monthly_by_month: dict[tuple[int, int], date] = {}
    expired = hub.expired_client()
    if expired is not None:
        _progress(f"Loading {base} monthly expiries…", 3)
        for d in expired.monthly_expiries(base):
            monthly_by_month[(d.year, d.month)] = d

    _progress("Resolving monthly futures…", 4)
    listed_expiries = _listed_option_expiries(base, opt_exch)
    if expired is not None:
        seen = set(listed_expiries)
        for d in expired.expiries(base):
            if d not in seen:
                listed_expiries.append(d)
                seen.add(d)
        listed_expiries.sort()
    segments: list[dict[str, Any]] = []
    cursor = date(window_start.year, window_start.month, 1)
    last_month = date(window_end.year, window_end.month, 1)
    month_n = 0
    walk = cursor
    while walk <= last_month:
        month_n += 1
        walk = _shift_month(walk, 1)
    month_i = 0
    while cursor <= last_month:
        month_i += 1
        _progress(
            f"Loading {base} futures for {cursor.strftime('%b %Y')} ({month_i}/{month_n})…",
            4 + (18 * month_i / max(month_n, 1)),
        )
        preferred_expiry = monthly_by_month.get((cursor.year, cursor.month))
        seg = _resolve_month_fut(
            hub, base, opt_exch, cursor.year, cursor.month,
            warmup_start, window_end, hist_interval,
            preferred=[preferred_expiry] if preferred_expiry else None,
        )
        if seg:
            in_window = [
                b for b in seg["bars"]
                if window_start <= _ist_date(b["open_ts"]) <= window_end
                and date(cursor.year, cursor.month, 1)
                <= _ist_date(b["open_ts"])
                <= date.fromisoformat(seg["expiry_date"])
            ]
            if in_window:
                seg["bars"] = in_window
                segments.append(seg)
        cursor = _shift_month(cursor, 1)

    method = _methodology(
        interval, months, starting_cash,
        entry_start_hhmm=meta["entry_start_hhmm"],
        entry_cutoff_hhmm=meta["entry_cutoff_hhmm"],
        square_off_hhmm=meta["square_off_hhmm"],
        params=bt_params,
    )
    if not segments:
        _progress("No futures history in this window", 100)
        plan_note = ""
        if expired is not None and getattr(expired, "plan_error", None):
            plan_note = " " + expired.plan_error
        hint = (
            ""
            if (broker or "").lower() in ("fyers", "upstox")
            else (
                f" {broker} resolves history through the symbol master, which is "
                "rebuilt daily and drops expired contracts — connect a Fyers "
                "session to backtest past expiries."
            )
        )
        hint = hint + plan_note
        return {
            "ok": False,
            "error": (
                "No monthly futures history in this window. Expired contracts "
                "must still be in the symbol master or fetchable from the broker."
                + hint
            ),
            "methodology": method,
        }

    # Spot index history (e.g. NIFTY/NSE_INDEX): replayed as spot ticks
    # alongside futures ticks so spot-signal scripts (9-21 EMA) run the
    # exact same logic as paper/live. Futures strategies ignore non-futures
    # ticks after their (time-throttled) monitor checks. If spot history is
    # unavailable, replay is futures-only, as before.
    _progress(f"Loading {base} spot history…", 24)
    spot_by_open: dict[int, dict[str, Any]] = {}
    if base and (underlying_exchange or "").upper() != opt_exch:
        for b in _session_bars(hub.bars(
            base, underlying_exchange, hist_interval, warmup_start, window_end,
        )):
            spot_by_open[int(b["open_ts"])] = b

    acc_trades: list[dict[str, Any]] = []
    acc_skips: list[dict[str, Any]] = []
    acc_equity: list[dict[str, Any]] = []
    acc_logs: list[str] = []
    acc_signal_events: list[dict[str, Any]] = []
    acc_charges = 0.0
    cash = float(starting_cash)
    peak = float(starting_cash)
    max_dd = 0.0
    max_dd_pct = 0.0
    last_ctx: Optional[BacktestContext] = None
    nseg = max(len(segments), 1)

    for si, seg in enumerate(segments):
        bars = seg["bars"]
        if not bars:
            continue
        start_ts = int(bars[0]["open_ts"])
        _progress(
            f"Replaying {seg['symbol']} ({si + 1}/{len(segments)})…",
            25 + (70 * si / nseg),
        )
        ctx = BacktestContext(
            underlying=base, underlying_exchange=underlying_exchange,
            product=product or "MIS", mode="backtest", hub=hub, interval=interval,
            range_start=warmup_start, range_end=window_end,
            cash=cash, starting_cash=starting_cash, fut=seg,
            opt_exchange=opt_exch, strike_step=step, now_ts=float(start_ts),
            peak_equity=peak, max_dd=max_dd, max_dd_pct=max_dd_pct,
            trades=acc_trades, skips=acc_skips, equity=acc_equity,
            broker=broker, auth_token=auth_token, config=config,
            signal_events=acc_signal_events, total_charges=acc_charges,
            **bt_params,
            _listed_expiries=listed_expiries,
            entry_start_hhmm=meta["entry_start_hhmm"],
            entry_cutoff_hhmm=meta["entry_cutoff_hhmm"],
            square_off_hhmm=meta["square_off_hhmm"],
        )
        instance = cls()
        ctx.log("segment %s  %d bars  cash=%.2f  listed_option_expiries=%d" % (
            seg["symbol"], len(bars), ctx.cash, len(listed_expiries),
        ))
        ctx.log(
            "session IST: entries %s-%s, square-off %s"
            % (
                _fmt_hhmm(ctx.entry_start_hhmm),
                _fmt_hhmm(ctx.entry_cutoff_hhmm),
                _fmt_hhmm(ctx.square_off_hhmm),
            )
        )
        try:
            instance.on_start(ctx)
        except Exception:
            logger.exception("backtest on_start failed")
            return {"ok": False, "error": "Strategy on_start raised — see server logs.", "methodology": method}
        minutes = python_market.interval_minutes(interval)
        nbar = max(len(bars), 1)
        for bi, bar in enumerate(bars):
            # Tick at the bar CLOSE with ltp=close: now_ist() is the close
            # time, so entry-window/square-off checks and fills (next open)
            # line up with live. Spot tick first, then futures.
            ctx.now_ts = float(bar["open_ts"] + minutes * 60)
            spot_bar = spot_by_open.get(int(bar["open_ts"]))
            ticks = []
            if spot_bar is not None:
                ticks.append({
                    "symbol": base, "exchange": underlying_exchange,
                    "ltp": spot_bar["close"], "timestamp": ctx.now_ts,
                })
            ticks.append({
                "symbol": seg["symbol"], "exchange": seg["exchange"],
                "ltp": bar["close"], "timestamp": ctx.now_ts,
            })
            for tick in ticks:
                try:
                    instance.on_tick(ctx, tick)
                except Exception:
                    logger.exception("backtest on_tick failed")
                    ctx.log("on_tick raised — bar skipped")
            bar_day = _ist_date(bar["open_ts"])
            session_end = (
                bi + 1 >= len(bars)
                or _ist_date(bars[bi + 1]["open_ts"]) != bar_day
            )
            if ctx._hhmm() >= ctx.square_off_hhmm or session_end:
                ctx.square_off_session()
            ctx.expire_open_options(session_end=session_end)
            ctx.mark_equity()
            if bi % 40 == 0:
                _progress(
                    f"Replaying {seg['symbol']} ({si + 1}/{len(segments)})  bar {bi + 1}/{len(bars)}",
                    25 + (70 * (si + (bi / nbar)) / nseg),
                )
        # Last bar already ticked at its close; no sentinel duplicate tick.
        ctx.force_expiry_close("monthly expiry")
        try:
            instance.on_stop(ctx)
        except Exception:
            logger.exception("backtest on_stop failed")
        ctx.flatten()
        cash, peak, max_dd, max_dd_pct = ctx.cash, ctx.peak_equity, ctx.max_dd, ctx.max_dd_pct
        acc_charges = ctx.total_charges
        acc_logs.extend(ctx.logs)
        last_ctx = ctx

    assert last_ctx is not None
    last_ctx.peak_equity = peak
    last_ctx.max_dd = max_dd
    last_ctx.max_dd_pct = max_dd_pct
    _progress("Summarizing trades…", 98)
    return {
        "ok": True,
        "error": None,
        "interval": interval,
        "ema_fast": meta["ema_fast"],
        "ema_slow": meta["ema_slow"],
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "contracts": [
            {
                "symbol": s["symbol"], "expiry": s.get("expiry_date"),
                "bars": len(s.get("bars") or []), "in_master": bool(s.get("in_master")),
            }
            for s in segments
        ],
        "summary": _summarize(last_ctx),
        "spot_bars": len(spot_by_open),
        "signal_events": acc_signal_events,
        "trades": last_ctx.trades,
        "skips": last_ctx.skips[-200:],
        "equity": _downsample_equity(last_ctx.equity),
        "logs": acc_logs[-250:],
        "missing_series": hub.missing[:40],
        "methodology": method,
    }
