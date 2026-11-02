"""
Upstox order API - place, modify, cancel orders and fetch orderbook/tradebook/positions/holdings.
Adapted from OpenAlgo's upstox order_api.py. Key change: accepts config dict instead of os.getenv.
"""

import json
import logging
import threading
import time

import httpx

from backend.broker.upstox.mapping.transform_data import (
    map_product_type,
    reverse_map_product_type,
    transform_data,
    transform_modify_order_data,
)
from backend.broker.upstox.mapping.order_data import (
    get_token_from_cache,
    get_brsymbol_from_cache,
    _get_symbol_from_cache,
)
from backend.utils.httpx_client import get_httpx_client

logger = logging.getLogger(__name__)

_API_BASE = "https://api.upstox.com"
_HFT_BASE = "https://api-hft.upstox.com"


def get_api_response(endpoint: str, auth: str, method: str = "GET", payload: str = "") -> dict:
    """Send request to Upstox API and return JSON response."""
    logger.debug("Requesting %s on endpoint: %s", method, endpoint)
    try:
        client = get_httpx_client()
        headers = {
            "Authorization": f"Bearer {auth}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        url = f"{_API_BASE}{endpoint}"

        if method == "GET":
            response = client.get(url, headers=headers)
        elif method == "POST":
            response = client.post(url, headers=headers, content=payload)
        elif method == "PUT":
            response = client.put(url, headers=headers, content=payload)
        elif method == "DELETE":
            response = client.delete(url, headers=headers)
        else:
            return {"status": "error", "message": f"Unsupported HTTP method: {method}"}

        response.raise_for_status()
        return response.json()

    except httpx.HTTPStatusError as e:
        error_response = e.response.text
        logger.error("HTTP error on %s: %s", endpoint, error_response)
        try:
            return e.response.json()
        except json.JSONDecodeError:
            return {"status": "error", "message": f"HTTP error: {error_response}"}
    except Exception as e:
        logger.error("Unexpected error on %s: %s", endpoint, e)
        return {"status": "error", "message": str(e)}


def get_order_book(auth: str) -> dict:
    """Fetch the order book."""
    return get_api_response("/v2/order/retrieve-all", auth)


def get_trade_book(auth: str) -> dict:
    """Fetch the trade book."""
    return get_api_response("/v2/order/trades/get-trades-for-day", auth)


def get_positions(auth: str) -> dict:
    """Fetch short-term positions."""
    return get_api_response("/v2/portfolio/short-term-positions", auth)


def get_holdings(auth: str) -> dict:
    """Fetch long-term holdings."""
    return get_api_response("/v2/portfolio/long-term-holdings", auth)


# --- Per-Symbol Smart Order Lock ---
_symbol_locks = {}
_symbol_locks_lock = threading.Lock()
_position_cache = {}
_position_cache_lock = threading.Lock()
_POSITION_CACHE_TTL = 1.0


def _get_symbol_lock(symbol, exchange, product):
    key = f"{symbol}:{exchange}:{product}"
    with _symbol_locks_lock:
        if key not in _symbol_locks:
            _symbol_locks[key] = threading.Lock()
        return _symbol_locks[key]


def _get_cached_positions(auth):
    with _position_cache_lock:
        now = time.monotonic()
        cached = _position_cache.get(auth)
        if cached and (now - cached["timestamp"]) < _POSITION_CACHE_TTL:
            return cached["data"]

    positions_data = get_positions(auth)
    with _position_cache_lock:
        _position_cache[auth] = {"data": positions_data, "timestamp": time.monotonic()}
    return positions_data


def _invalidate_position_cache(auth):
    with _position_cache_lock:
        _position_cache.pop(auth, None)


def _get_br_symbol(symbol: str, exchange: str) -> str:
    """Look up broker symbol from in-memory cache."""
    return get_brsymbol_from_cache(symbol, exchange) or symbol


def _get_token(symbol: str, exchange: str) -> str | None:
    """Look up instrument token from in-memory cache."""
    return get_token_from_cache(symbol, exchange)


def _get_symbol(token: str, exchange: str = "") -> str | None:
    """Look up OpenBull symbol from in-memory cache."""
    return _get_symbol_from_cache(token)


def get_open_position(tradingsymbol, exchange, product, auth):
    """Get the net quantity of an open position for a given symbol."""
    try:
        br_symbol = _get_br_symbol(tradingsymbol, exchange)
        # Convert OpenBull product (CNC/NRML/MIS) to Upstox product (D/I)
        upstox_product = map_product_type(product)
        positions_data = _get_cached_positions(auth)
        net_qty = "0"

        if (
            positions_data
            and positions_data.get("status") == "success"
            and positions_data.get("data")
        ):
            for position in positions_data["data"]:
                # Upstox raw fields: trading_symbol (with underscore), product (D/I)
                pos_symbol = position.get("trading_symbol") or position.get("tradingsymbol", "")
                if (
                    pos_symbol == br_symbol
                    and position.get("exchange") == exchange
                    and position.get("product") == upstox_product
                ):
                    net_qty = position.get("quantity", "0")
                    break

        return net_qty
    except Exception:
        logger.error("Error getting open position for %s", tradingsymbol)
        return "0"


def _hft_headers(auth: str) -> dict:
    return {
        "Authorization": f"Bearer {auth}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _attach_status(response):
    response.status = response.status_code
    return response


def _parse_error_body(response) -> dict:
    try:
        return response.json()
    except json.JSONDecodeError:
        return {"status": "error", "message": response.text}


def _first_order_id(response_data: dict) -> str | None:
    """V3 returns data.order_ids[]; V2 returned data.order_id."""
    payload = response_data.get("data") if isinstance(response_data, dict) else None
    if not isinstance(payload, dict):
        return None
    order_ids = payload.get("order_ids")
    if isinstance(order_ids, list) and order_ids:
        return str(order_ids[0])
    order_id = payload.get("order_id")
    return str(order_id) if order_id else None


def place_order_api(data: dict, auth: str) -> tuple:
    """Place an order via Upstox Place Order V3 (HFT). Returns (response, response_data, order_id)."""
    logger.info("Placing order with data: %s", data)
    try:
        token = _get_token(data["symbol"], data["exchange"])
        if not token:
            return None, {"status": "error", "message": "Instrument token not found"}, None

        payload = transform_data(data, token)
        client = get_httpx_client()
        response = client.post(
            f"{_HFT_BASE}/v3/order/place",
            headers=_hft_headers(auth),
            json=payload,
        )
        response.raise_for_status()
        _attach_status(response)

        response_data = response.json()
        if response_data.get("status") == "success":
            order_id = _first_order_id(response_data)
            logger.info(
                "Upstox V3 place_order ok order_id=%s latency=%s payload=%s",
                order_id,
                (response_data.get("metadata") or {}).get("latency"),
                payload,
            )
            return response, response_data, order_id
        logger.error("Upstox V3 place_order unsuccessful: %s", response_data)
        return response, response_data, None

    except httpx.HTTPStatusError as e:
        _attach_status(e.response)
        error_body = _parse_error_body(e.response)
        logger.error(
            "Upstox place_order HTTP %s: %s",
            e.response.status_code,
            error_body,
        )
        return e.response, error_body, None
    except Exception as e:
        logger.error("Unexpected error in place_order_api: %s", e)
        return None, {"status": "error", "message": str(e)}, None


def place_smartorder_api(data: dict, auth: str) -> tuple:
    """Place a smart order by comparing desired position with current position."""
    try:
        symbol = data.get("symbol")
        exchange = data.get("exchange")
        product = data.get("product")
        symbol_lock = _get_symbol_lock(symbol, exchange, product)

        with symbol_lock:
            position_size = int(data.get("position_size", "0"))
            current_position = int(get_open_position(symbol, exchange, map_product_type(product), auth))

            if position_size == 0 and current_position == 0 and int(data.get("quantity", 0)) != 0:
                return place_order_api(data, auth)

            if position_size == current_position:
                msg = "No action needed. Position size matches current position."
                if int(data.get("quantity", 0)) == 0:
                    msg = "No open position found. Not placing exit order."
                return None, {"status": "success", "message": msg}, None

            if position_size > current_position:
                action, quantity = "BUY", position_size - current_position
            else:
                action, quantity = "SELL", current_position - position_size

            order_data = data.copy()
            order_data["action"] = action
            order_data["quantity"] = str(quantity)

            res, response, orderid = place_order_api(order_data, auth)
            _invalidate_position_cache(auth)
            return res, response, orderid

    except Exception as e:
        logger.error("Unexpected error in place_smartorder_api: %s", e)
        return None, {"status": "error", "message": str(e)}, None


def _extract_error_message(response_data: dict, fallback: str) -> str:
    """Extract human-readable error from Upstox response (top-level or nested errors array)."""
    msg = response_data.get("message")
    if msg:
        return msg
    errors = response_data.get("errors")
    if isinstance(errors, list) and errors:
        return errors[0].get("message", fallback)
    return fallback


def cancel_order(orderid: str, auth: str) -> tuple[dict, int]:
    """Cancel a specific order by its ID via Cancel Order V3."""
    try:
        client = get_httpx_client()
        response = client.delete(
            f"{_HFT_BASE}/v3/order/cancel",
            headers=_hft_headers(auth),
            params={"order_id": orderid},
        )
        response.raise_for_status()
        response_data = response.json()
        if response_data.get("status") == "success":
            canceled_id = response_data.get("data", {}).get("order_id")
            return {"status": "success", "orderid": canceled_id}, 200
        return {
            "status": "error",
            "message": _extract_error_message(response_data, "Failed to cancel order"),
        }, 400
    except httpx.HTTPStatusError as e:
        error_body = _parse_error_body(e.response)
        return {
            "status": "error",
            "message": _extract_error_message(error_body, "Failed to cancel order"),
        }, e.response.status_code
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


def modify_order(data: dict, auth: str) -> tuple[dict, int]:
    """Modify an existing order via Modify Order V3."""
    try:
        payload = transform_modify_order_data(data)
        client = get_httpx_client()
        response = client.put(
            f"{_HFT_BASE}/v3/order/modify",
            headers=_hft_headers(auth),
            json=payload,
        )
        response.raise_for_status()
        response_data = response.json()
        if response_data.get("status") == "success":
            modified_id = response_data.get("data", {}).get("order_id")
            return {"status": "success", "orderid": modified_id}, 200
        return {
            "status": "error",
            "message": _extract_error_message(response_data, "Failed to modify order"),
        }, 400
    except httpx.HTTPStatusError as e:
        error_body = _parse_error_body(e.response)
        return {
            "status": "error",
            "message": _extract_error_message(error_body, "Failed to modify order"),
        }, e.response.status_code
    except Exception as e:
        return {"status": "error", "message": str(e)}, 500


def cancel_all_orders_api(data: dict, auth: str) -> tuple[list, list]:
    """Cancel all open and trigger-pending orders."""
    try:
        order_book_response = get_order_book(auth)
        if order_book_response.get("status") != "success":
            return [], []

        orders_to_cancel = [
            order for order in order_book_response.get("data", [])
            if order.get("status") in ["open", "trigger pending"]
        ]

        if not orders_to_cancel:
            return [], []

        canceled_orders, failed_cancellations = [], []
        for order in orders_to_cancel:
            orderid = order["order_id"]
            cancel_response, status_code = cancel_order(orderid, auth)
            if status_code == 200:
                canceled_orders.append(orderid)
            else:
                failed_cancellations.append(orderid)

        return canceled_orders, failed_cancellations

    except Exception:
        logger.error("Error canceling all orders")
        return [], []


def close_all_positions(current_api_key: str, auth: str) -> tuple[dict, int]:
    """Close all open positions."""
    try:
        positions_response = get_positions(auth)
        if positions_response.get("status") != "success" or not positions_response.get("data"):
            return {"message": "No Open Positions Found"}, 200

        for position in positions_response["data"]:
            if int(position.get("quantity", 0)) == 0:
                continue

            action = "SELL" if int(position["quantity"]) > 0 else "BUY"
            quantity = abs(int(position["quantity"]))
            symbol = _get_symbol(position["instrument_token"], position["exchange"])

            if not symbol:
                continue

            place_order_payload = {
                "apikey": current_api_key,
                "strategy": "Squareoff",
                "symbol": symbol,
                "action": action,
                "exchange": position["exchange"],
                "pricetype": "MARKET",
                "product": reverse_map_product_type(position["exchange"], position["product"]),
                "quantity": str(quantity),
            }
            place_order_api(place_order_payload, auth)

        return {"status": "success", "message": "All Open Positions SquaredOff"}, 200

    except Exception:
        logger.error("Error closing all positions")
        return {"status": "error", "message": "Failed to close all positions"}, 500
