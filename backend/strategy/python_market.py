"""Market-data helpers for ``strategy_kind='code'`` scripts.

User code cannot import OpenBull modules. These helpers are exposed on
``ctx`` so a Python strategy can:

* resolve the monthly futures contract
* build closed candles (history + live ticks)
* compute indicators (TA-Lib via ``talib_indicators``)
* read the option chain and pick the highest-OI / nearest strictly ITM
  CE/PE, or the ATM CE/PE (weekly by caller-chosen expiry rank)
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from backend.services.history_service import get_history_with_auth
from backend.services.option_chain_service import get_option_chain
from backend.services.option_symbol_service import _lookup_option_in_db
from backend.strategy import symbol_resolver

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
_CHAIN_TTL_SEC = 20.0
_MAX_CLOSED_BARS = 500


def interval_minutes(interval: str) -> int:
    raw = (interval or "5m").strip().lower()
    if raw.endswith("m"):
        return max(1, int(raw[:-1] or 5))
    if raw.endswith("h"):
        return max(1, int(raw[:-1] or 1) * 60)
    if raw in ("d", "1d"):
        return 24 * 60
    return 5


def ist_clock(ts: Optional[float] = None) -> dict[str, Any]:
    """IST wall clock (or ``ts``) as hour/minute and ``hhmm`` like 1515."""
    if ts is None:
        dt = datetime.now(IST)
    else:
        dt = datetime.fromtimestamp(float(ts), IST)
    return {
        "hour": dt.hour,
        "minute": dt.minute,
        "second": dt.second,
        "hhmm": dt.hour * 100 + dt.minute,
        "time": dt.strftime("%H:%M:%S"),
    }


def bar_open_ts(ts: float, minutes: int) -> int:
    """Floor ``ts`` to the IST-aligned bar open for ``minutes``."""
    dt = datetime.fromtimestamp(float(ts), IST)
    floored = (dt.minute // minutes) * minutes
    return int(dt.replace(minute=floored, second=0, microsecond=0).timestamp())


def ema(values: list[float], period: int) -> list[Optional[float]]:
    """EMA aligned to ``values`` (TA-Lib). First ``period-1`` entries are None."""
    from backend.strategy.talib_indicators import ema as talib_ema
    return talib_ema(values, period)


def fut_exchange(underlying_exchange: str) -> str:
    exch = (underlying_exchange or "").upper()
    if exch in ("NSE", "NSE_INDEX"):
        return "NFO"
    if exch in ("BSE", "BSE_INDEX"):
        return "BFO"
    return exch or "NFO"


def resolve_futures(
    underlying: str,
    underlying_exchange: str,
    expiry_rank: str = "current_month",
) -> Optional[dict[str, Any]]:
    """Resolve ``NIFTY{DDMMMYY}FUT`` (or BANKNIFTY, etc.) for an expiry rank."""
    base = (underlying or "").strip().upper()
    if not base:
        return None
    ok, data, _ = symbol_resolver.list_expiries(base, underlying_exchange, "futures")
    dates = (data or {}).get("data") or []
    if not ok or not dates:
        logger.warning("No futures expiries for %s on %s", base, underlying_exchange)
        return None
    resolved, _ = symbol_resolver.resolve_expiry_rank(expiry_rank, dates)
    if not resolved:
        return None
    compact = resolved.replace("-", "").upper()
    symbol = f"{base}{compact}FUT"
    exch = fut_exchange(underlying_exchange)
    details = _lookup_option_in_db(symbol, exch)
    if not details:
        logger.warning("FUT not in symtoken: %s on %s", symbol, exch)
        return None
    lot = details.get("lotsize") or 1
    try:
        lot_i = int(lot)
    except (TypeError, ValueError):
        lot_i = 1
    return {
        "symbol": details["symbol"],
        "exchange": details["exchange"],
        "lotsize": lot_i,
        "tick_size": details.get("tick_size"),
        "expiry": details.get("expiry"),
        "expiry_compact": compact,
        "expiry_rank": expiry_rank,
    }


def fetch_candles(
    *,
    symbol: str,
    exchange: str,
    interval: str,
    days: int,
    auth_token: Optional[str],
    broker: Optional[str],
    config: Optional[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not auth_token or not broker:
        logger.warning("candles: broker auth missing — cannot load history")
        return []
    end = datetime.now(IST).date()
    start = end - timedelta(days=max(1, int(days)))
    ok, payload, _ = get_history_with_auth(
        symbol=symbol,
        exchange=exchange,
        interval=interval,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        auth_token=auth_token,
        broker=broker,
        config=config,
    )
    if not ok:
        logger.warning("candles: history failed for %s/%s: %s", symbol, exchange, payload)
        return []
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    minutes = interval_minutes(interval)
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            ts = float(row["timestamp"])
            close = float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            volume = int(float(row.get("volume") or 0))
        except (TypeError, ValueError):
            volume = 0
        try:
            oi = int(float(row.get("oi") or 0))
        except (TypeError, ValueError):
            oi = 0
        out.append({
            "timestamp": int(ts),
            "open_ts": bar_open_ts(ts, minutes),
            "open": float(row.get("open") or close),
            "high": float(row.get("high") or close),
            "low": float(row.get("low") or close),
            "close": close,
            "volume": volume,
            "oi": oi,
        })
    return out


def is_itm(option_type: str, strike: Any, spot: Any) -> bool:
    """True only for strictly in-the-money vs ``spot``. ATM and OTM are False.

    CE is ITM when strike < spot. PE is ITM when strike > spot.
    """
    try:
        k = float(strike)
        px = float(spot)
    except (TypeError, ValueError):
        return False
    if px <= 0:
        return False
    kind = (option_type or "").upper()
    if kind == "CE":
        return k < px
    if kind == "PE":
        return k > px
    return False


def _expiry_date_iso(resolved: Any) -> Optional[str]:
    """Resolved expiry (``DD-MMM-YY`` or ``DDMMMYY``) as ISO ``YYYY-MM-DD``."""
    raw = str(resolved or "").strip().upper()
    for fmt in ("%d-%b-%y", "%d%b%y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _fetch_chain_rows(
    *,
    underlying: str,
    underlying_exchange: str,
    option_type: str,
    expiry_rank: str,
    strike_count: int,
    auth_token: Optional[str],
    broker: Optional[str],
    config: Optional[dict[str, Any]],
    caller: str,
) -> Optional[tuple[list[dict[str, Any]], float, Any, int]]:
    """All quoted legs of one option type at the requested expiry rank.

    Returns ``(rows, spot, atm, atm_oi)``. Each row carries ``moneyness``
    (``ATM`` when its strike equals the chain ATM strike, ``ITM`` when
    strictly in the money vs spot, else ``OTM``), the compact ``expiry``
    (``DDMMMYY``), ISO ``expiry_date``, and ``bid``/``ask`` when the chain
    leg provides them. Callers filter/select from these rows.
    """
    if not auth_token or not broker:
        logger.warning("%s: broker auth missing", caller)
        return None
    opt_type = (option_type or "CE").upper()
    if opt_type not in ("CE", "PE"):
        raise ValueError("option_type must be CE or PE")
    ok, data, _ = symbol_resolver.list_expiries(
        underlying, underlying_exchange, "options",
    )
    dates = (data or {}).get("data") or []
    if not ok or not dates:
        return None
    resolved, _ = symbol_resolver.resolve_expiry_rank(expiry_rank, dates)
    if not resolved:
        return None
    compact = resolved.replace("-", "").upper()
    expiry_date = _expiry_date_iso(resolved)
    # Chain is ATM-centered; request both sides so the ITM wing is deep enough.
    width = max(15, min(int(strike_count or 40), 50))
    ok_c, chain_resp, _ = get_option_chain(
        underlying=underlying.upper(),
        exchange=underlying_exchange,
        expiry_date=compact,
        strike_count=width,
        auth_token=auth_token,
        broker=broker,
        config=config,
    )
    if not ok_c:
        logger.warning("%s: chain failed: %s", caller, chain_resp)
        return None
    chain = chain_resp.get("chain") or []
    opt_exch = symbol_resolver.option_exchange_for(underlying_exchange)
    atm = chain_resp.get("atm_strike")
    try:
        spot = float(chain_resp.get("underlying_ltp") or atm or 0)
    except (TypeError, ValueError):
        spot = float(atm or 0)
    rows: list[dict[str, Any]] = []
    atm_oi = 0
    for row in chain:
        leg = (row or {}).get(opt_type.lower())
        if not isinstance(leg, dict) or not leg.get("symbol"):
            continue
        strike = row.get("strike")
        try:
            oi = int(float(leg.get("oi") or 0))
        except (TypeError, ValueError):
            oi = 0
        try:
            lot_i = int(leg.get("lotsize") or 1)
        except (TypeError, ValueError):
            lot_i = 1
        if atm is not None and strike == atm:
            atm_oi = oi
        if atm is not None and _as_float(strike) == _as_float(atm) and _as_float(atm) > 0:
            moneyness = "ATM"
        elif is_itm(opt_type, strike, spot):
            moneyness = "ITM"
        else:
            moneyness = "OTM"
        row: dict[str, Any] = {
            "symbol": leg["symbol"],
            "exchange": opt_exch,
            "option_type": opt_type,
            "strike": strike,
            "oi": oi,
            "ltp": _usable_price(leg),
            "lotsize": lot_i,
            "expiry": compact,
            "expiry_date": expiry_date,
            "atm_strike": atm,
            "spot": spot,
            "moneyness": moneyness,
        }
        for key in ("bid", "ask"):
            if key in leg:
                row[key] = _as_float(leg.get(key))
        rows.append(row)
    return rows, spot, atm, atm_oi


def _fetch_itm_chain(
    *,
    underlying: str,
    underlying_exchange: str,
    option_type: str,
    expiry_rank: str,
    strike_count: int,
    auth_token: Optional[str],
    broker: Optional[str],
    config: Optional[dict[str, Any]],
    caller: str,
) -> Optional[tuple[list[dict[str, Any]], float, Any, int]]:
    """Strictly-ITM legs of the requested expiry. Returns (rows, spot, atm, atm_oi)."""
    found = _fetch_chain_rows(
        underlying=underlying, underlying_exchange=underlying_exchange,
        option_type=option_type, expiry_rank=expiry_rank,
        strike_count=strike_count, auth_token=auth_token,
        broker=broker, config=config, caller=caller,
    )
    if found is None:
        return None
    rows, spot, atm, atm_oi = found
    opt_type = (option_type or "CE").upper()
    itm_rows = [r for r in rows if is_itm(opt_type, r.get("strike"), spot)]
    for row in itm_rows:
        row["moneyness"] = "ITM"
    return itm_rows, spot, atm, atm_oi


def fetch_highest_oi(
    *,
    underlying: str,
    underlying_exchange: str,
    option_type: str,
    expiry_rank: str,
    strike_count: int,
    auth_token: Optional[str],
    broker: Optional[str],
    config: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Pick the ITM CE or PE with the highest open interest.

    ATM and OTM are ignored even if their OI is larger. The chain is fetched
    wide enough to see many ITM strikes; among those, the highest OI wins.
    """
    found = _fetch_itm_chain(
        underlying=underlying, underlying_exchange=underlying_exchange,
        option_type=option_type, expiry_rank=expiry_rank,
        strike_count=strike_count, auth_token=auth_token,
        broker=broker, config=config, caller="highest_oi",
    )
    if found is None:
        return None
    rows, spot, atm, atm_oi = found
    opt_type = (option_type or "CE").upper()
    best: Optional[dict[str, Any]] = None
    best_oi = -1
    for packed in rows:
        oi = int(packed["oi"])
        if oi > best_oi:
            best_oi = oi
            best = packed
        elif oi == best_oi and best is not None and oi > 0:
            # Same OI: nearer-ITM usually has tighter markets than deep ITM.
            try:
                if abs(float(packed["strike"]) - spot) < abs(float(best["strike"]) - spot):
                    best = packed
            except (TypeError, ValueError):
                pass
    if best is not None and best_oi > 0:
        best["selection"] = "highest_oi"
        logger.info(
            "highest_oi ITM %s %s oi=%s strike=%s spot=%.2f (ATM %s oi=%s skipped, %d ITM quotes)",
            opt_type, best["symbol"], best_oi, best.get("strike"), spot, atm, atm_oi, len(rows),
        )
        return best
    logger.warning(
        "highest_oi: no ITM %s with OI>0 (spot=%.2f ATM=%s, %d ITM quotes)",
        opt_type, spot, atm, len(rows),
    )
    return None


def fetch_nearest_itm(
    *,
    underlying: str,
    underlying_exchange: str,
    option_type: str,
    expiry_rank: str,
    strike_count: int,
    auth_token: Optional[str],
    broker: Optional[str],
    config: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Closest strictly-ITM strike to spot that is actually quoted."""
    found = _fetch_itm_chain(
        underlying=underlying, underlying_exchange=underlying_exchange,
        option_type=option_type, expiry_rank=expiry_rank,
        strike_count=strike_count, auth_token=auth_token,
        broker=broker, config=config, caller="nearest_itm",
    )
    if found is None:
        return None
    rows, spot, atm, _ = found
    opt_type = (option_type or "CE").upper()
    priced = [r for r in rows if _as_float(r.get("ltp")) > 0]
    if not priced:
        logger.warning(
            "nearest_itm: no priced ITM %s (spot=%.2f ATM=%s, %d ITM quotes)",
            opt_type, spot, atm, len(rows),
        )
        return None
    best = min(priced, key=lambda r: abs(_as_float(r.get("strike")) - spot))
    best["selection"] = "nearest_itm"
    logger.info(
        "nearest_itm ITM %s %s strike=%s ltp=%s spot=%.2f (%d ITM quotes)",
        opt_type, best["symbol"], best.get("strike"), best.get("ltp"), spot, len(rows),
    )
    return best


def fetch_atm(
    *,
    underlying: str,
    underlying_exchange: str,
    option_type: str,
    expiry_rank: str,
    strike_count: int,
    auth_token: Optional[str],
    broker: Optional[str],
    config: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """ATM CE or PE at the requested expiry rank (e.g. ``current_week``).

    ATM is the chain's ``atm_strike`` when present; otherwise the listed
    strike nearest spot. Returns the same pick shape as the ITM helpers
    plus ``expiry_date`` (ISO) and ``bid``/``ask`` when quoted, with
    ``moneyness="ATM"`` and ``selection="atm"``. Returns ``None`` when the
    chain is unavailable or the ATM leg has no usable price — a different
    strike is never substituted for an unpriced ATM leg.
    """
    found = _fetch_chain_rows(
        underlying=underlying, underlying_exchange=underlying_exchange,
        option_type=option_type, expiry_rank=expiry_rank,
        strike_count=strike_count, auth_token=auth_token,
        broker=broker, config=config, caller="atm",
    )
    if found is None:
        return None
    rows, spot, atm, _ = found
    opt_type = (option_type or "CE").upper()
    if not rows:
        logger.warning(
            "atm: no %s legs in chain (spot=%.2f ATM=%s)", opt_type, spot, atm,
        )
        return None
    atm_px = _as_float(atm)
    if atm_px > 0:
        candidates = [r for r in rows if _as_float(r.get("strike")) == atm_px]
        best = candidates[0] if candidates else min(
            rows, key=lambda r: abs(_as_float(r.get("strike")) - atm_px),
        )
    else:
        best = min(rows, key=lambda r: abs(_as_float(r.get("strike")) - spot))
    if _as_float(best.get("ltp")) <= 0:
        logger.warning(
            "atm: ATM %s %s strike=%s has no usable price (spot=%.2f ATM=%s)",
            opt_type, best.get("symbol"), best.get("strike"), spot, atm,
        )
        return None
    best["moneyness"] = "ATM"
    best["selection"] = "atm"
    best["chain_atm_strike"] = atm
    best["atm_strike"] = best.get("strike")
    logger.info(
        "atm ATM %s %s strike=%s ltp=%s spot=%.2f expiry=%s (%s)",
        opt_type, best["symbol"], best.get("strike"), best.get("ltp"),
        spot, best.get("expiry"), best.get("expiry_date"),
    )
    return best


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _usable_price(leg: dict[str, Any]) -> float:
    """Last price, or the previous close / bid-ask when the broker sent 0.

    A missing instrument token (incomplete symbol cache) still yields 0 for
    every field. A live quote with only a close or a two-sided market does not.
    """
    for key in ("ltp", "prev_close", "close"):
        px = _as_float(leg.get(key))
        if px > 0:
            return px
    bid = _as_float(leg.get("bid"))
    ask = _as_float(leg.get("ask"))
    if bid > 0 and ask > 0:
        return (bid + ask) / 2.0
    if bid > 0:
        return bid
    if ask > 0:
        return ask
    return 0.0


def fetch_available_cash(
    *,
    mode: str,
    user_id: Optional[int],
    auth_token: Optional[str],
    broker: Optional[str],
    config: Optional[dict[str, Any]],
) -> float:
    """Available cash for this run. Sandbox ledger vs live broker funds."""
    if (mode or "").lower() == "sandbox":
        if user_id is None:
            return 0.0
        from backend.services.sandbox_service import get_funds as sbx_funds

        ok, payload, _ = sbx_funds(user_id)
        if not ok:
            logger.warning("funds: sandbox snapshot failed: %s", payload)
            return 0.0
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return 0.0
        return max(0.0, _as_float(data.get("availablecash")))

    if not auth_token or not broker:
        logger.warning("funds: live funds need broker auth")
        return 0.0
    from backend.services.funds_service import get_funds_with_auth

    ok, payload, _ = get_funds_with_auth(auth_token, broker, config, user_id=None)
    if not ok:
        logger.warning("funds: broker snapshot failed: %s", payload)
        return 0.0
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return 0.0
    return max(0.0, _as_float(data.get("availablecash")))


def size_lots(
    *,
    available: float,
    premium: float,
    lotsize: int,
    fraction: float = 0.8,
) -> dict[str, Any]:
    """How many option lots fit in ``fraction`` of available cash.

    Long options debit full premium, so cost per lot = premium × lotsize.
    """
    frac = float(fraction)
    if frac <= 0 or frac > 1:
        frac = 0.8
    lot_i = max(1, int(lotsize or 1))
    prem = max(0.0, float(premium or 0))
    cash = max(0.0, float(available or 0))
    budget = cash * frac
    cost_per_lot = prem * lot_i
    lots = 0
    if cost_per_lot > 0:
        lots = int(budget // cost_per_lot)
    return {
        "lots": lots,
        "qty": lots * lot_i,
        "available": round(cash, 2),
        "budget": round(budget, 2),
        "cost_per_lot": round(cost_per_lot, 2),
        "premium": prem,
        "lotsize": lot_i,
        "fraction": frac,
    }
