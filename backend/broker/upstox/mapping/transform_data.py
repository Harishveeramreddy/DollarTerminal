"""
Upstox data transformation - maps OpenBull order format to Upstox API V3 format.
https://upstox.com/developer/api-documentation/v3/place-order
"""

import logging

logger = logging.getLogger(__name__)


def _as_int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _as_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def transform_data(data: dict, token: str) -> dict:
    """Transform OpenBull order data to Upstox Place Order V3 body."""
    order_type = map_order_type(data["pricetype"])
    payload = {
        "quantity": _as_int(data["quantity"]),
        "product": map_product_type(data["product"]),
        "validity": "DAY",
        "price": _as_float(data.get("price", 0)),
        "instrument_token": token,
        "order_type": order_type,
        "transaction_type": str(data["action"]).upper(),
        "disclosed_quantity": _as_int(data.get("disclosed_quantity", 0)),
        "trigger_price": _as_float(data.get("trigger_price", 0)),
        "is_amo": False,
        "slice": True,
    }
    tag = data.get("strategy") or data.get("tag")
    if tag:
        payload["tag"] = str(tag)[:40]
    # UDAPI1158: unprotected MARKET/SL-M from API is rejected. -1 = automatic protection.
    if order_type in ("MARKET", "SL-M"):
        payload["market_protection"] = -1
    return payload


def transform_modify_order_data(data: dict) -> dict:
    """Transform modify order data to Upstox Modify Order V3 body."""
    order_type = map_order_type(data["pricetype"])
    payload = {
        "quantity": _as_int(data["quantity"]),
        "validity": "DAY",
        "price": _as_float(data.get("price", 0)),
        "order_id": str(data["orderid"]),
        "order_type": order_type,
        "disclosed_quantity": _as_int(data.get("disclosed_quantity", 0)),
        "trigger_price": _as_float(data.get("trigger_price", 0)),
    }
    if order_type in ("MARKET", "SL-M"):
        payload["market_protection"] = -1
    return payload


def map_order_type(pricetype: str) -> str:
    """Map OpenBull pricetype to Upstox order_type."""
    order_type_mapping = {
        "MARKET": "MARKET",
        "LIMIT": "LIMIT",
        "SL": "SL",
        "SL-M": "SL-M",
    }
    if pricetype not in order_type_mapping:
        logger.warning("Unknown pricetype '%s'. Defaulting to 'MARKET'.", pricetype)
        return "MARKET"
    return order_type_mapping[pricetype]


def map_product_type(product: str) -> str:
    """Map OpenBull product type to Upstox product type."""
    product_type_mapping = {
        "CNC": "D",
        "NRML": "D",
        "MIS": "I",
    }
    if product not in product_type_mapping:
        logger.warning("Unknown product type '%s'. Defaulting to 'I' (Intraday).", product)
        return "I"
    return product_type_mapping[product]


def reverse_map_product_type(exchange: str, product: str) -> str | None:
    """Reverse map Upstox product type to OpenBull product type."""
    exchange_mapping_for_d = {
        "NSE": "CNC",
        "BSE": "CNC",
        "NFO": "NRML",
        "BFO": "NRML",
        "MCX": "NRML",
        "CDS": "NRML",
    }
    if product == "D":
        return exchange_mapping_for_d.get(exchange)
    elif product == "I":
        return "MIS"
    else:
        logger.warning("Unknown product type '%s' for reverse mapping.", product)
        return None
