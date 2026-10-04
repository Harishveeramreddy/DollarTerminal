"""Upstox expired-instrument history for backtests.

The live symbol master only contains contracts that are still trading, so a
multi-month replay cannot see last month's Bank Nifty future or its monthly
options. These endpoints return expiries, contracts, and candles for contracts
that have already settled. Upstox keeps about six months of expiries.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from typing import Any, Optional
from urllib.parse import quote

from backend.broker.upstox.api.data import _headers
from backend.utils.httpx_client import get_httpx_client

logger = logging.getLogger(__name__)

_BASE = "https://api.upstox.com/v2/expired-instruments"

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
        out: list[date] = []
        raw = payload.get("data") if isinstance(payload, dict) else None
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
            rows = payload.get("data") if isinstance(payload, dict) else None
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
            rows = payload.get("data") if isinstance(payload, dict) else None
            self._options[cache_key] = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
        want = (option_type or "").upper()
        for row in self._options[cache_key]:
            if str(row.get("instrument_type") or "").upper() != want:
                continue
            try:
                if abs(float(row.get("strike_price")) - float(strike)) > 0.01:
                    continue
            except (TypeError, ValueError):
                continue
            if monthly_only and row.get("weekly") is True:
                continue
            token = row.get("instrument_key")
            if token:
                return str(token)
        return None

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
        chunk_days = 365 if wire == "day" else 30
        encoded = quote(expired_key, safe="")
        out: list[dict[str, Any]] = []
        cur = start
        while cur <= end:
            chunk_end = min(cur + timedelta(days=chunk_days - 1), end)
            path = (
                f"/historical-candle/{encoded}/{wire}/"
                f"{chunk_end.isoformat()}/{cur.isoformat()}"
            )
            payload = self._get(path, None)
            data = payload.get("data") if isinstance(payload, dict) else None
            candles = data.get("candles") if isinstance(data, dict) else None
            if isinstance(candles, list):
                out.extend(_candle_rows(candles))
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
        if self.plan_error:
            return {}
        try:
            client = get_httpx_client()
            resp = client.get(
                _BASE + path,
                headers=_headers(self.auth_token),
                params=params,
                timeout=30,
            )
        except Exception:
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
            logger.warning(self.plan_error)
        else:
            logger.info(
                "Upstox expired %s -> %s %s", path, resp.status_code, message,
            )
        return {}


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
