"""Strategy module event types.

Events fall into two layers:

1. **Config events** (Phase 1) — fired from the CRUD router on strategy
   create / update / delete / token rotate / live-enable. ``run_id=None``.

2. **Runtime events** (Phase 4+) — fired from the engine while a run is
   live. Always carry ``run_id``. These are the canonical risk-event
   audit trail (SL hit, target hit, lock-profit, etc.) and are persisted
   to ``sm_strategy_event``.

Every event maps to one of the ``kind`` enum values documented in the
plan (Section 4.1.5). Topic strings are the same as the kind for routing
simplicity. Severity is per-event so the audit subscriber can colour rows.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from backend.utils.event_bus import Event

# ``SmStrategyEvent.kind`` is String(40); signal kinds are capped to fit.
MAX_SIGNAL_KIND_LEN = 40
_SIGNAL_KIND_INVALID = re.compile(r"[^a-z0-9_]+")
# Payload keys that must never reach the audit table / WS fan-out.
_SECRET_KEY_PARTS = (
    "token", "secret", "password", "passwd", "api_key", "apikey",
    "credential", "private_key",
)
# Short names matched as whole key segments only (so "opinion" survives).
_SECRET_KEY_SEGMENTS = frozenset({"auth", "pin", "totp"})


def _is_secret_key(name: str) -> bool:
    lowered = name.lower()
    if any(part in lowered for part in _SECRET_KEY_PARTS):
        return True
    segments = [s for s in re.split(r"[^a-z0-9]+", lowered) if s]
    return any(seg in _SECRET_KEY_SEGMENTS for seg in segments)


def sanitize_signal_kind(kind: Any) -> str:
    """Normalize a user-supplied signal kind to ``[a-z0-9_]``, max 40 chars.

    ``"ema921_trigger"`` passes through unchanged; anything unusable
    becomes ``"signal"`` so the event still lands in the audit table.
    """
    cleaned = _SIGNAL_KIND_INVALID.sub("_", str(kind or "").strip().lower())
    cleaned = cleaned.strip("_")[:MAX_SIGNAL_KIND_LEN].strip("_")
    return cleaned or "signal"


def sanitize_signal_payload(value: Any, _depth: int = 0) -> Any:
    """Recursively coerce ``value`` to JSON-safe data for the audit payload.

    Keeps dict/list/str/int/float/bool/None; non-finite floats become
    None, tuples become lists, other types become their string form, and
    secret-looking dict keys are dropped entirely.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value
    if _depth >= 6:
        return str(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if _is_secret_key(name):
                continue
            out[name] = sanitize_signal_payload(item, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [sanitize_signal_payload(item, _depth + 1) for item in value]
    return str(value)


@dataclass
class StrategyConfigEvent(Event):
    """Base for config-layer events. ``run_id`` is always None."""

    user_id: int = 0
    strategy_id: int = 0
    run_id: Optional[int] = None
    leg_id: Optional[int] = None
    severity: str = "info"
    message: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


# --- config events (Phase 1) -------------------------------------------------


@dataclass
class StrategyCreatedEvent(StrategyConfigEvent):
    topic: str = "strategy.created"


@dataclass
class StrategyUpdatedEvent(StrategyConfigEvent):
    topic: str = "strategy.updated"


@dataclass
class StrategyDeletedEvent(StrategyConfigEvent):
    topic: str = "strategy.deleted"


@dataclass
class WebhookTokenRotatedEvent(StrategyConfigEvent):
    topic: str = "strategy.webhook_token_rotated"


@dataclass
class LiveEnabledEvent(StrategyConfigEvent):
    """Fired when a user explicitly opts a strategy into live mode (Phase 7+)."""
    topic: str = "strategy.live_enabled"


# --- run lifecycle events (Phase 4+) -----------------------------------------


@dataclass
class RunStartedEvent(StrategyConfigEvent):
    topic: str = "strategy.run_started"


@dataclass
class RunStoppedEvent(StrategyConfigEvent):
    topic: str = "strategy.run_stopped"


# --- leg entry / exit events (Phase 4+) --------------------------------------


@dataclass
class LegEntryPlacedEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_entry_placed"


@dataclass
class LegEntryFilledEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_entry_filled"


@dataclass
class LegEntryRejectedEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_entry_rejected"


@dataclass
class LegExitPlacedEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_exit_placed"


@dataclass
class LegExitFilledEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_exit_filled"


@dataclass
class LegExitRejectedEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_exit_rejected"


# --- per-leg risk events (Phase 6) -------------------------------------------


@dataclass
class LegSlHitEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_sl_hit"


@dataclass
class LegTargetHitEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_target_hit"


@dataclass
class LegTrailArmedEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_trail_armed"


@dataclass
class LegTrailAdvancedEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_trail_advanced"


@dataclass
class LegCloseManualEvent(StrategyConfigEvent):
    topic: str = "strategy.leg_close_manual"


# --- strategy-level risk events (Phase 7) ------------------------------------


@dataclass
class OverallSlHitEvent(StrategyConfigEvent):
    topic: str = "strategy.overall_sl_hit"


@dataclass
class OverallTargetHitEvent(StrategyConfigEvent):
    topic: str = "strategy.overall_target_hit"


@dataclass
class LockProfitArmedEvent(StrategyConfigEvent):
    topic: str = "strategy.lock_profit_armed"


@dataclass
class LockProfitFloorAdvancedEvent(StrategyConfigEvent):
    topic: str = "strategy.lock_profit_floor_advanced"


@dataclass
class LockProfitTriggeredEvent(StrategyConfigEvent):
    topic: str = "strategy.lock_profit_triggered"


@dataclass
class TrailToEntryActivatedEvent(StrategyConfigEvent):
    topic: str = "strategy.trail_to_entry_activated"


# --- Kill-switch events ---------------------------------------------------

@dataclass
class KillSwitchActivatedEvent(StrategyConfigEvent):
    """Operator pressed the kill switch (or it auto-triggered). The engine
    has already cancelled pending orders, flattened positions, and set
    webhook_locked=True before this event fires."""
    topic: str = "strategy.kill_switch_activated"


@dataclass
class WebhookUnlockedEvent(StrategyConfigEvent):
    """Operator explicitly cleared the kill-switch lock - webhooks are
    now accepted again (but the strategy still has to be manually
    started to resume entries)."""
    topic: str = "strategy.webhook_unlocked"


# --- structured strategy signal events (code strategies) ---------------------


@dataclass
class StrategySignalEvent(StrategyConfigEvent):
    """Free-form structured signal emitted by a code strategy via
    ``ctx.signal_event(kind, payload, message)``.

    The topic is derived from ``kind`` (``strategy.<kind>``) so the audit
    subscriber's ``_kind_from_topic`` lands the kind verbatim in
    ``SmStrategyEvent.kind`` (String(40) — kinds are sanitized/capped).
    Subscribers must use the ``strategy.*`` wildcard to receive these,
    since kinds are chosen by strategy code at runtime.
    """

    kind: str = "signal"

    def __post_init__(self) -> None:
        self.kind = sanitize_signal_kind(self.kind)
        self.topic = f"strategy.{self.kind}"
        payload = sanitize_signal_payload(self.payload or {})
        self.payload = payload if isinstance(payload, dict) else {"value": payload}
