"""Upstox expired-instrument history for backtests.

The live symbol master only contains contracts that are still trading, so a
multi-month replay cannot see last month's Bank Nifty future or its monthly
options. These endpoints return expiries, contracts, and candles for contracts
that have already settled. Upstox keeps about six months of expiries.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote

from backend.broker.upstox.api.data import _headers
from backend.utils.httpx_client import get_httpx_client

logger = logging.getLogger(__name__)

_BASE = "https://api.upstox.com/v2/expired-instruments"
_IST = timezone(timedelta(hours=5, minutes=30))

# Index instrument keys Upstox expects. The symbol master is preferred when
# it still has the underlying.
_INDEX_KEYS = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "BANKNIFTY": "NSE_INDEX|Nifty Bank",
    "FINNIFTY": "NSE_INDEX|Nifty Fin Service",
    "MIDCPNIFTY": "NSE_INDEX|NIFTY MID SELECT",
    "SENSEX": "BSE_INDEX|SENSEX",
    "BANKEX": "BSE_INDEX|BANKEX",
}

_INTERVALS = {
    "1m": "1minute",
    "3m": "3minute",
    "5m": "5minute",
    "15m": "15minute",
    "30m": "30minute",
    "D": "day",
    "1d": "day",
}


class ExpiredClient:
    def __init__(self, auth_token: str) -> None:
        self.auth_token = auth_token
        self.plan_error: Optional[str] = None
        self.last_error: Optional[str] = None
        self._expiries: dict[str, list[date]] = {}
        self._futures: dict[tuple[str, str], Optional[dict[str, Any]]] = {}
        self._options: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def expiries(self, underlying: str) -> list[date]:
        key = self._underlying_key(underlying)
        if not key:
            return []
        if key in self._expiries:
            return list(self._expiries[key])
        payload = self._get("/expiries", {"instrument_key": key})
        if not _payload_ok(payload):
            return []
        out: list[date] = []
        raw = payload.get("data")
        if isinstance(raw, list):
            for item in raw:
                parsed = _parse_iso_date(str(item))
                if parsed is not None:
                    out.append(parsed)
        out = sorted(set(out))
        self._expiries[key] = out
        return list(out)

    def monthly_expiries(self, underlying: str) -> list[date]:
        """Last expiry in each calendar month. That is the monthly contract."""
        by_month: dict[tuple[int, int], date] = {}
        for d in self.expiries(underlying):
            slot = (d.year, d.month)
            if slot not in by_month or d > by_month[slot]:
                by_month[slot] = d
        return [by_month[k] for k in sorted(by_month)]

    def future_key(self, underlying: str, expiry: date) -> Optional[str]:
        key = self._underlying_key(underlying)
        if not key:
            return None
        cache_key = (key, expiry.isoformat())
        if cache_key not in self._futures:
            payload = self._get(
                "/future/contract",
                {"instrument_key": key, "expiry_date": expiry.isoformat()},
            )
            if not _payload_ok(payload):
                return None
            rows = payload.get("data")
            chosen = None
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and row.get("instrument_key"):
                        chosen = row
                        break
            self._futures[cache_key] = chosen
        row = self._futures[cache_key]
        if not row:
            return None
        return str(row["instrument_key"])

    def option_key(
        self,
        underlying: str,
        expiry: date,
        strike: float,
        option_type: str,
        *,
        monthly_only: bool,
    ) -> Optional[str]:
        key = self._underlying_key(underlying)
        if not key:
            return None
        cache_key = (key, expiry.isoformat())
        if cache_key not in self._options:
            payload = self._get(
                "/option/contract",
                {"instrument_key": key, "expiry_date": expiry.isoformat()},
            )
            if not _payload_ok(payload):
                # A rejected expiry will not start working mid-run. A timeout
                # might, so that one is not cached.
                if self.plan_error or "UDAPI" in (self.last_error or ""):
                    self._options[cache_key] = []
                return None
            rows = payload.get("data")
            self._options[cache_key] = (
                [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
            )
        row = _pick_option_row(
            self._options[cache_key], strike, option_type, monthly_only,
        )
        if not row:
            return None
        return str(row["instrument_key"])

    def candles(
        self,
        expired_key: str,
        interval: str,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        wire = _INTERVALS.get(interval)
        if not wire or not expired_key:
            return []
        rows = self._candle_pages(expired_key, wire, start, end)
        if rows is None and wire in ("3minute", "5minute", "15minute"):
            # UDAPI1020 still rejects some minute intervals. 1-minute is
            # accepted; fold it up to the bar the backtest asked for.
            minutes = int(wire.replace("minute", ""))
            raw = self._candle_pages(expired_key, "1minute", start, end)
            if not raw:
                return []
            logger.info(
                "Upstox expired %s rejected; aggregated %d 1-minute bars to %dm",
                wire, len(raw), minutes,
            )
            return _aggregate_bars(raw, minutes)
        return rows or []

    def _candle_pages(
        self, expired_key: str, wire: str, start: date, end: date,
    ) -> Optional[list[dict[str, Any]]]:
        """Candles for one interval. None means the interval itself was rejected."""
        chunk_days = 365 if wire == "day" else 28
        encoded = quote(expired_key, safe="")
        out: list[dict[str, Any]] = []
        cur = start
        while cur <= end:
            span = chunk_days
            page: Optional[list] = None
            chunk_end = min(cur + timedelta(days=span - 1), end)
            while span >= 1:
                chunk_end = min(cur + timedelta(days=span - 1), end)
                path = (
                    f"/historical-candle/{encoded}/{wire}/"
                    f"{chunk_end.isoformat()}/{cur.isoformat()}"
                )
                payload = self._get(path, None)
                data = payload.get("data") if isinstance(payload, dict) else None
                candles = data.get("candles") if isinstance(data, dict) else None
                if isinstance(candles, list):
                    page = candles
                    break
                err = self.last_error or ""
                if _is_interval_error(err):
                    return None
                if span == 1 or not _is_range_error(err):
                    break
                span = max(1, span // 2)
            if page:
                out.extend(_candle_rows(page))
            cur = chunk_end + timedelta(days=1)
            if cur <= end:
                time.sleep(0.12)
        return out

    def _underlying_key(self, underlying: str) -> Optional[str]:
        base = (underlying or "").upper()
        cached = _index_key_from_db(base)
        if cached:
            return cached
        return _INDEX_KEYS.get(base)

    def _get(self, path: str, params: Optional[dict[str, str]]) -> dict[str, Any]:
        self.last_error = None
        if self.plan_error:
            self.last_error = self.plan_error
            return {}
        try:
            client = get_httpx_client()
            resp = client.get(
                _BASE + path,
                headers=_headers(self.auth_token),
                params=params,
                timeout=30,
            )
        except Exception as exc:
            self.last_error = str(exc)
            logger.debug("Upstox expired request failed: %s", path, exc_info=True)
            return {}
        if resp.status_code == 200:
            try:
                body = resp.json()
            except Exception:
                return {}
            return body if isinstance(body, dict) else {}
        message = ""
        try:
            body = resp.json()
            errors = body.get("errors") if isinstance(body, dict) else None
            if isinstance(errors, list) and errors:
                message = str(errors[0].get("message") or errors[0].get("errorCode") or "")
            elif isinstance(body, dict):
                message = str(body.get("message") or "")
        except Exception:
            message = resp.text[:200]
        if resp.status_code in (400, 403) and (
            "UDAPI1149" in message or "Plus" in message
        ):
            self.plan_error = (
                "Upstox expired-contract history needs an Upstox Plus plan. "
                "Without it only the current month can be backtested."
            )
            self.last_error = self.plan_error
            logger.warning(self.plan_error)
        else:
            self.last_error = message or f"HTTP {resp.status_code}"
            logger.info(
                "Upstox expired %s -> %s %s", path, resp.status_code, message,
            )
        return {}


def _payload_ok(payload: Any) -> bool:
    return isinstance(payload, dict) and payload.get("status") == "success"


def _is_weekly(row: dict[str, Any]) -> bool:
    flag = row.get("weekly")
    if isinstance(flag, str):
        return flag.strip().lower() == "true"
    return flag is True


def _pick_option_row(
    rows: list[dict[str, Any]],
    strike: float,
    option_type: str,
    monthly_only: bool,
) -> Optional[dict[str, Any]]:
    """Match strike and CE/PE. Weeklies win unless the underlying is monthly-only.

    A monthly expiry date lists both contracts at the same strike. The first
    row is often the monthly one; a current-week symbol needs ``weekly: true``.
    """
    want = (option_type or "").upper()
    matches: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("instrument_type") or "").upper() != want:
            continue
        try:
            if abs(float(row.get("strike_price")) - float(strike)) > 0.01:
                continue
        except (TypeError, ValueError):
            continue
        matches.append(row)
    if monthly_only:
        matches = [row for row in matches if not _is_weekly(row)]
    else:
        weeklies = [row for row in matches if _is_weekly(row)]
        if weeklies:
            matches = weeklies
    for row in matches:
        if row.get("instrument_key"):
            return row
    return None


def _is_interval_error(message: str) -> bool:
    text = message or ""
    return "UDAPI1020" in text or "Interval accepts" in text


def _is_range_error(message: str) -> bool:
    text = (message or "").lower()
    return (
        "allowed limit" in text
        or "date range" in text
        or "difference between" in text
    )


def _aggregate_bars(rows: list[dict[str, Any]], minutes: int) -> list[dict[str, Any]]:
    """Fold 1-minute candles into IST-aligned bars of ``minutes``."""
    buckets: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for row in sorted(rows, key=lambda item: int(item["timestamp"])):
        open_ts = _bar_open_ts(int(row["timestamp"]), minutes)
        slot = buckets.get(open_ts)
        if slot is None:
            order.append(open_ts)
            buckets[open_ts] = {
                "timestamp": open_ts,
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
                "volume": int(row.get("volume") or 0),
                "oi": int(row.get("oi") or 0),
            }
            continue
        slot["high"] = max(slot["high"], row["high"])
        slot["low"] = min(slot["low"], row["low"])
        slot["close"] = row["close"]
        slot["volume"] = int(slot["volume"]) + int(row.get("volume") or 0)
        slot["oi"] = int(row.get("oi") or 0)
    return [buckets[key] for key in order]


def _bar_open_ts(ts: int, minutes: int) -> int:
    dt = datetime.fromtimestamp(ts, _IST)
    floored = (dt.minute // minutes) * minutes
    return int(dt.replace(minute=floored, second=0, microsecond=0).timestamp())


def _parse_iso_date(raw: str) -> Optional[date]:
    text = (raw or "").strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _candle_rows(candles: list) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for candle in candles:
        if not isinstance(candle, (list, tuple)) or len(candle) < 5:
            continue
        ts = _unix_seconds(candle[0])
        if ts is None:
            continue
        try:
            out.append({
                "timestamp": ts,
                "open": float(candle[1]),
                "high": float(candle[2]),
                "low": float(candle[3]),
                "close": float(candle[4]),
                "volume": int(float(candle[5])) if len(candle) > 5 and candle[5] is not None else 0,
                "oi": int(float(candle[6])) if len(candle) > 6 and candle[6] is not None else 0,
            })
        except (TypeError, ValueError):
            continue
    return out


def _unix_seconds(ts: Any) -> Optional[int]:
    if isinstance(ts, str):
        try:
            return int(datetime.fromisoformat(ts).timestamp())
        except ValueError:
            return None
    if isinstance(ts, (int, float)):
        value = float(ts)
        if value > 1e12:
            value = value / 1000.0
        return int(value)
    return None


def _index_key_from_db(symbol: str) -> Optional[str]:
    if not symbol:
        return None
    try:
        from backend.services.market_data_service import _run_query
    except Exception:
        return None
    try:
        rows = _run_query(
            "SELECT token FROM symtoken "
            "WHERE symbol = :sym AND exchange IN ('NSE_INDEX', 'BSE_INDEX') "
            "AND token IS NOT NULL AND token != '' LIMIT 1",
            {"sym": symbol},
        )
    except Exception:
        logger.debug("index key lookup failed for %s", symbol, exc_info=True)
        return None
    if not rows or not rows[0] or not rows[0][0]:
        return None
    token = str(rows[0][0])
    return token if "|" in token else None
