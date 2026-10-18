"""Fill-based position and realized P&L.

An order that is only accepted, still open with zero filled quantity, rejected,
or cancelled does not change the position and does not book P&L. Realized P&L
uses the filled quantity and the average fill price. A partial exit books P&L
on the closed quantity and leaves the remainder open. A new entry from a flat
position starts that trade's realized P&L at zero.
"""

from __future__ import annotations

from typing import Any, Optional

_COMPLETE = {"complete", "filled", "executed"}
_PARTIAL = {"partially_filled", "partial"}
_DEAD = {"rejected", "reject", "cancelled", "canceled"}
_QUOTE_ONLY = {"accepted", "pending", "created", "submitted", "trigger_pending"}


def normalize_status(raw: Optional[str]) -> str:
    text = (raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    if text in ("completed", "filled", "executed"):
        return "complete"
    if text in ("partial", "partiallyfilled", "partially_filled"):
        return "partially_filled"
    if text == "canceled":
        return "cancelled"
    if text == "reject":
        return "rejected"
    return text or "pending"


def new_pnl_state() -> dict[str, Any]:
    return {"positions": {}, "day_realized": 0.0, "orders": {}}


def _position(state: dict[str, Any], key: tuple[str, str]) -> dict[str, Any]:
    positions = state.setdefault("positions", {})
    pos = positions.get(key)
    if pos is None:
        pos = {"qty": 0, "avg_entry": 0.0, "trade_realized": 0.0}
        positions[key] = pos
    return pos


def _result(
    pos: dict[str, Any],
    state: dict[str, Any],
    *,
    applied: bool,
    reason: str,
    closed: bool = False,
    partial: bool = False,
    fill_qty: int = 0,
    fill_price: float | None = None,
    trade_delta: float = 0.0,
) -> dict[str, Any]:
    return {
        "applied": applied,
        "closed": closed,
        "partial": partial,
        "reason": reason,
        "qty_after": int(pos.get("qty") or 0),
        "avg_entry": float(pos.get("avg_entry") or 0.0),
        "fill_qty": int(fill_qty),
        "fill_price": fill_price,
        "trade_delta": float(trade_delta),
        "trade_realized": float(pos.get("trade_realized") or 0.0),
        "day_realized": float(state.get("day_realized") or 0.0),
    }


def apply_fill(state: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Apply one broker fill snapshot. ``filled_qty`` / ``avg_fill_price`` are cumulative for ``order_id``."""
    exchange = str(event.get("exchange") or "").upper()
    symbol = str(event.get("symbol") or "").upper()
    key = (exchange, symbol)
    pos = _position(state, key)
    status = normalize_status(event.get("status"))
    action = str(event.get("action") or "").upper()

    if status in _DEAD:
        return _result(pos, state, applied=False, reason=status)

    # Accepted / pending is not a fill, even if the caller attached a quote.
    if status in _QUOTE_ONLY:
        return _result(pos, state, applied=False, reason="awaiting_fill")

    try:
        filled_qty = int(event.get("filled_qty") or 0)
    except (TypeError, ValueError):
        filled_qty = 0
    try:
        avg_price = float(event.get("avg_fill_price") or 0.0)
    except (TypeError, ValueError):
        avg_price = 0.0

    if status == "open" and filled_qty <= 0:
        return _result(pos, state, applied=False, reason="awaiting_fill")
    if status not in _COMPLETE and status not in _PARTIAL and status != "open":
        return _result(pos, state, applied=False, reason="not_filled")
    if filled_qty <= 0 or avg_price <= 0:
        return _result(pos, state, applied=False, reason="no_fill_price")

    order_id = event.get("order_id")
    delta_qty = filled_qty
    delta_price = avg_price
    if order_id:
        orders = state.setdefault("orders", {})
        prev = orders.get(str(order_id)) or {"qty": 0, "value": 0.0}
        prev_qty = int(prev.get("qty") or 0)
        prev_value = float(prev.get("value") or 0.0)
        if filled_qty < prev_qty:
            filled_qty = prev_qty
        delta_qty = filled_qty - prev_qty
        total_value = avg_price * filled_qty
        delta_value = total_value - prev_value
        if delta_qty <= 0:
            return _result(pos, state, applied=False, reason="already_booked")
        delta_price = delta_value / delta_qty
        orders[str(order_id)] = {"qty": filled_qty, "value": total_value}

    if action == "BUY":
        prev_qty = int(pos.get("qty") or 0)
        if prev_qty <= 0:
            pos["trade_realized"] = 0.0
            pos["avg_entry"] = delta_price
            pos["qty"] = delta_qty
        else:
            new_qty = prev_qty + delta_qty
            pos["avg_entry"] = (
                (float(pos.get("avg_entry") or 0.0) * prev_qty) + (delta_price * delta_qty)
            ) / new_qty
            pos["qty"] = new_qty
        return _result(
            pos, state, applied=True, reason="filled",
            fill_qty=delta_qty, fill_price=delta_price,
        )

    held = int(pos.get("qty") or 0)
    sold = min(delta_qty, held)
    if sold <= 0 or float(pos.get("avg_entry") or 0.0) <= 0:
        return _result(pos, state, applied=False, reason="no_open_position")

    trade_delta = (delta_price - float(pos["avg_entry"])) * sold
    pos["trade_realized"] = float(pos.get("trade_realized") or 0.0) + trade_delta
    state["day_realized"] = float(state.get("day_realized") or 0.0) + trade_delta
    pos["qty"] = held - sold
    closed = pos["qty"] <= 0
    if closed:
        pos["qty"] = 0
        pos["avg_entry"] = 0.0
    return _result(
        pos, state,
        applied=True,
        reason="filled",
        closed=closed,
        partial=not closed,
        fill_qty=sold,
        fill_price=delta_price,
        trade_delta=trade_delta,
    )


def apply_leg_execution(
    leg: dict[str, Any],
    *,
    order_kind: str,
    avg_fill_price: float,
    filled_qty: int,
) -> dict[str, Any]:
    """Update one Redis leg from an actual fill.

    Entry replaces qty with the filled quantity (idempotent for a repeated
    entry snapshot) and starts a clean trade P&L when the leg was flat.
    An exit books realized P&L on ``filled_qty`` only. The leg stays open
    when quantity remains.
    """
    filled_qty = int(filled_qty)
    price = float(avg_fill_price)
    if order_kind == "entry":
        was_open = leg.get("status") == "open" and int(leg.get("qty") or 0) > 0
        if not was_open:
            leg["trade_realized_pnl"] = 0.0
            leg["trade_unrealized_pnl"] = 0.0
        leg["entry_avg"] = price
        leg["qty"] = filled_qty
        leg["status"] = "open"
        return {"realized_delta": 0.0, "closed": False, "remaining_qty": filled_qty}

    entry_avg = leg.get("entry_avg")
    side = leg.get("current_side")
    delta = 0.0
    if entry_avg is not None and side in ("long", "short") and filled_qty > 0:
        sign = 1 if side == "long" else -1
        delta = (price - float(entry_avg)) * filled_qty * sign
        leg["trade_realized_pnl"] = float(leg.get("trade_realized_pnl") or 0.0) + delta
        leg["realized_pnl"] = float(leg.get("realized_pnl") or 0.0) + delta

    known = leg.get("qty")
    remaining = 0 if known is None else int(known) - filled_qty
    if remaining > 0:
        leg["qty"] = remaining
        leg["status"] = "open"
        leg["last_exit_avg"] = price
        leg["trade_unrealized_pnl"] = 0.0
        return {"realized_delta": delta, "closed": False, "remaining_qty": remaining}

    leg["qty"] = 0
    leg["exit_avg"] = price
    leg["status"] = "closed"
    leg["current_side"] = None
    leg["mtm"] = 0.0
    leg["trade_unrealized_pnl"] = 0.0
    return {"realized_delta": delta, "closed": True, "remaining_qty": 0}
