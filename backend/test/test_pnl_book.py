"""Realized P&L is booked from fills, including partial exits."""

from backend.strategy.pnl_book import apply_fill, apply_leg_execution, new_pnl_state


def _event(**overrides):
    event = {
        "order_id": "1",
        "exchange": "NFO",
        "symbol": "NIFTYCE",
        "action": "BUY",
        "status": "complete",
        "filled_qty": 0,
        "avg_fill_price": 0.0,
    }
    event.update(overrides)
    return event


def _pos(state):
    return state["positions"][("NFO", "NIFTYCE")]


def test_full_round_trip_uses_fill_prices_not_zero():
    state = new_pnl_state()
    apply_fill(state, _event(order_id="buy", action="BUY", filled_qty=390, avg_fill_price=98.70))
    result = apply_fill(state, _event(
        order_id="sell", action="SELL", filled_qty=390, avg_fill_price=87.35,
    ))
    assert result["closed"] is True
    assert abs(result["trade_realized"] - ((87.35 - 98.70) * 390)) < 1e-6
    assert abs(result["trade_realized"] - (-4426.50)) < 1e-6
    assert _pos(state)["qty"] == 0


def test_new_trade_does_not_inherit_previous_realized_pnl():
    state = new_pnl_state()
    apply_fill(state, _event(order_id="b1", action="BUY", filled_qty=65, avg_fill_price=100))
    apply_fill(state, _event(order_id="s1", action="SELL", filled_qty=65, avg_fill_price=110))
    opened = apply_fill(state, _event(order_id="b2", action="BUY", filled_qty=65, avg_fill_price=90))
    assert opened["trade_realized"] == 0.0
    assert _pos(state)["qty"] == 65
    assert abs(state["day_realized"] - (10 * 65)) < 1e-6
    closed = apply_fill(state, _event(order_id="s2", action="SELL", filled_qty=65, avg_fill_price=80))
    assert abs(closed["trade_realized"] - ((80 - 90) * 65)) < 1e-6
    assert abs(closed["trade_delta"] - ((80 - 90) * 65)) < 1e-6


def test_partial_exit_books_only_the_sold_quantity():
    state = new_pnl_state()
    apply_fill(state, _event(order_id="buy", action="BUY", filled_qty=260, avg_fill_price=120.10))
    partial = apply_fill(state, _event(
        order_id="part", action="SELL", filled_qty=195, avg_fill_price=131.40,
    ))
    assert partial["partial"] is True
    assert partial["closed"] is False
    assert _pos(state)["qty"] == 65
    assert abs(partial["trade_realized"] - ((131.40 - 120.10) * 195)) < 1e-6
    assert abs(partial["trade_realized"] - 2203.50) < 1e-6
    final = apply_fill(state, _event(
        order_id="rest", action="SELL", filled_qty=65, avg_fill_price=119.90,
    ))
    assert final["closed"] is True
    assert abs(final["trade_delta"] - ((119.90 - 120.10) * 65)) < 1e-6
    assert abs(final["trade_realized"] - 2190.50) < 1e-6
    assert _pos(state)["qty"] == 0


def test_accepted_or_open_without_fill_does_not_close_or_book_pnl():
    state = new_pnl_state()
    apply_fill(state, _event(order_id="buy", action="BUY", filled_qty=195, avg_fill_price=120.10))
    accepted = apply_fill(state, _event(
        order_id="sell", action="SELL", status="accepted",
        filled_qty=195, avg_fill_price=87.35,
    ))
    assert accepted["applied"] is False
    assert accepted["reason"] == "awaiting_fill"
    assert _pos(state)["qty"] == 195
    assert state["day_realized"] == 0.0
    waiting = apply_fill(state, _event(
        order_id="sell2", action="SELL", status="open", filled_qty=0, avg_fill_price=None,
    ))
    assert waiting["applied"] is False
    assert _pos(state)["qty"] == 195
    assert state["day_realized"] == 0.0


def test_partial_broker_fill_updates_qty_and_average():
    state = new_pnl_state()
    first = apply_fill(state, _event(
        order_id="entry", action="BUY", status="partially_filled",
        filled_qty=130, avg_fill_price=131.20,
    ))
    assert first["applied"] is True
    assert _pos(state)["qty"] == 130
    assert abs(_pos(state)["avg_entry"] - 131.20) < 1e-9
    average = (130 * 131.20 + 65 * 131.50) / 195
    second = apply_fill(state, _event(
        order_id="entry", action="BUY", status="complete",
        filled_qty=195, avg_fill_price=average,
    ))
    assert second["applied"] is True
    assert _pos(state)["qty"] == 195
    assert abs(_pos(state)["avg_entry"] - average) < 1e-9
    assert abs(second["fill_price"] - 131.50) < 1e-9
    assert second["fill_qty"] == 65


def test_leg_partial_exit_stays_open_and_new_entry_resets_trade_pnl():
    leg = {
        "qty": 260,
        "entry_avg": 120.10,
        "current_side": "long",
        "status": "open",
        "realized_pnl": 0.0,
        "trade_realized_pnl": 0.0,
    }
    first = apply_leg_execution(leg, order_kind="exit", avg_fill_price=131.40, filled_qty=195)
    assert first["closed"] is False
    assert leg["status"] == "open"
    assert leg["qty"] == 65
    assert leg["current_side"] == "long"
    assert abs(leg["realized_pnl"] - 2203.50) < 1e-6
    second = apply_leg_execution(leg, order_kind="exit", avg_fill_price=119.90, filled_qty=65)
    assert second["closed"] is True
    assert leg["status"] == "closed"
    assert leg["qty"] == 0
    assert leg["current_side"] is None
    assert abs(leg["realized_pnl"] - 2190.50) < 1e-6
    apply_leg_execution(leg, order_kind="entry", avg_fill_price=80.0, filled_qty=65)
    assert leg["status"] == "open"
    assert leg["qty"] == 65
    assert leg["trade_realized_pnl"] == 0.0
    assert abs(leg["realized_pnl"] - 2190.50) < 1e-6
