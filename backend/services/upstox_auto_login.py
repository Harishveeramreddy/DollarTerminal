"""Fully automatic daily Upstox login via the TOTP token endpoint.

Multi-user security model:
- This algo serves multiple people. Each user opts in individually in
  Broker Configuration and supplies their own Upstox PIN + TOTP secret
  (and optionally their own static-IP proxy URL). Those values are stored
  Fernet-encrypted on that user's ``BrokerConfig`` row — never in env
  vars, never committed, never logged or included in alerts, and never
  returned by the API.
- ``UPSTOX_AUTO_LOGIN_ENABLED`` is only the admin master kill switch
  (default false). The scheduler/CLI iterate every Upstox config with
  ``auto_login_enabled=true`` sequentially; one user's failure never
  stops the others.
- Active-broker preservation: auto-login refreshes the Upstox token but
  does NOT switch a user away from another active broker. Upstox is
  marked active only if it already was, or if no broker was active
  (enabling auto-login then implies Upstox is the intended broker).
- Egress: a user's own proxy URL, when set, is used for their TOTP login
  + profile verification. Otherwise the shared QuotaGuard client is
  used. NOTE: the order/data paths still use the shared global proxy
  (they receive only an auth token, no user context), so per-user
  static-IP routing for live orders is a documented limitation — see
  docs/upstox-auto-login.md.
- Credential rejections are never retried (lockout risk); only transient
  network/429/5xx failures retry, with a fresh TOTP each time.

Heavy imports (SQLAlchemy, models, httpx client) are lazy so the pure
TOTP/retry/config logic can be unit-tested without the full app stack.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import struct
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timezone
from typing import Any, Callable, Mapping
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from backend.utils.redaction import redact_secrets

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
BROKER_NAME = "upstox"
LOGIN_TYPE = "totp_auto"
SCHEDULE_HOUR = 8
SCHEDULE_MINUTE = 50
MAX_ATTEMPTS = 3
# Pause between users: spreads TOTP-login calls out (rate-limit friendly)
# and avoids every account hitting Upstox in the same second.
INTER_USER_DELAY_SECONDS = 2.0
# Upstox tokens expire at 03:30 IST the day after issue. A token stored
# before 03:30 today therefore expires today and must not be reused.
TOKEN_EXPIRY_TIME = dtime(3, 30)


class AutoLoginConfigError(ValueError):
    """Auto-login configuration is incomplete/invalid (secret-free msg)."""


@dataclass(frozen=True)
class AutoLoginSettings:
    """Admin-level settings only. Per-user PIN/TOTP live in the DB."""

    enabled: bool = False  # master kill switch
    require_proxy: bool = True
    alert_webhook_url: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "AutoLoginSettings":
        source = os.environ if env is None else env
        return cls(
            enabled=parse_bool(source.get("UPSTOX_AUTO_LOGIN_ENABLED")),
            require_proxy=parse_bool(
                source.get("UPSTOX_AUTO_LOGIN_REQUIRE_PROXY"), default=True
            ),
            alert_webhook_url=(source.get("ALERT_WEBHOOK_URL") or "").strip(),
        )

    @classmethod
    def from_settings(cls, settings: Any) -> "AutoLoginSettings":
        """Build from app Settings (which also reads a local .env file)."""
        return cls(
            enabled=bool(getattr(settings, "upstox_auto_login_enabled", False)),
            require_proxy=bool(
                getattr(settings, "upstox_auto_login_require_proxy", True)
            ),
            alert_webhook_url=str(getattr(settings, "alert_webhook_url", "") or "").strip(),
        )


@dataclass
class AutoLoginResult:
    status: str  # success | skipped | dry_run | failed | disabled
    attempts: int = 0
    error_category: str | None = None
    message: str = ""
    user_id: int | None = None
    username: str | None = None
    verified: bool | None = None

    @property
    def ok(self) -> bool:
        return self.status in {"success", "skipped", "dry_run"}


@dataclass
class AutoLoginSummary:
    """Aggregate of a multi-user run."""

    status: str  # success | partial | failed | skipped | dry_run | disabled
    results: list[AutoLoginResult] = field(default_factory=list)
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status in {"success", "skipped", "dry_run"}

    def count(self, status: str) -> int:
        return sum(1 for r in self.results if r.status == status)

    @property
    def attempts(self) -> int:
        return sum(r.attempts for r in self.results)


@dataclass
class AutoLoginTarget:
    """One user's decrypted auto-login inputs. Secrets excluded from repr."""

    user_id: int
    username: str
    api_key: str = field(repr=False)
    pin: str = field(default="", repr=False)
    totp_secret: str = field(default="", repr=False)
    proxy_url: str = field(default="", repr=False)
    config_is_active: bool = False
    other_broker_active: bool = False
    existing_token_updated_at: datetime | None = None
    existing_token_revoked: bool = True

    @property
    def activate_broker(self) -> bool:
        """Mark Upstox active only if it already is, or nothing else is."""
        return self.config_is_active or not self.other_broker_active

    def validate(self, *, global_proxy_configured: bool, require_proxy: bool) -> None:
        validate_pin(self.pin)
        decode_totp_secret(self.totp_secret)
        if self.proxy_url:
            validate_proxy_url(self.proxy_url)
        elif require_proxy and not global_proxy_configured:
            raise AutoLoginConfigError(
                "No static-IP proxy configured for this user (per-user proxy "
                "URL or QUOTAGUARDSTATIC_URL); refusing auto-login from a "
                "non-whitelisted egress IP"
            )


def parse_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def validate_pin(pin: str) -> str:
    pin = (pin or "").strip()
    if not re.fullmatch(r"\d{6}", pin):
        raise AutoLoginConfigError("Upstox PIN must be exactly 6 digits")
    return pin


def validate_proxy_url(url: str) -> str:
    """Validate an http(s) proxy URL without echoing it (it has a password)."""
    url = (url or "").strip()
    parsed = urlparse(url)
    try:
        port = parsed.port
    except ValueError:
        port = None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or port is None:
        raise AutoLoginConfigError(
            "Proxy URL must look like http://username:password@host:port"
        )
    return url


def resolve_auto_login_values(
    *,
    broker_name: str,
    pin: str | None,
    totp_secret: str | None,
    proxy_url: str | None,
    auto_login_enabled: bool | None,
    clear_pin: bool,
    clear_totp_secret: bool,
    clear_proxy_url: bool,
    existing: Any,
    encrypt_fn: Callable[[str], str],
) -> dict:
    """Validate/resolve write-only auto-login fields for a config save.

    Empty input keeps the stored (encrypted) value; clear_* removes it.
    Returns BrokerConfig column values. Raises AutoLoginConfigError with
    a secret-free message. ``existing`` may be None (first-time setup).
    """
    wants_auto = any([
        pin, totp_secret, proxy_url, auto_login_enabled,
        clear_pin, clear_totp_secret, clear_proxy_url,
    ])
    if broker_name != BROKER_NAME:
        if wants_auto:
            raise AutoLoginConfigError(
                "Auto-login fields are only supported for Upstox."
            )
        return {}

    def resolve(new_value, stored, clear, validate):
        if clear:
            return None
        if new_value:
            return encrypt_fn(validate(new_value))
        return stored

    def _totp(value: str) -> str:
        decode_totp_secret(value)  # validates; raises secret-free error
        return value.strip()

    encrypted_pin = resolve(
        pin, getattr(existing, "encrypted_pin", None), clear_pin, validate_pin
    )
    encrypted_totp = resolve(
        totp_secret, getattr(existing, "encrypted_totp_secret", None),
        clear_totp_secret, _totp,
    )
    encrypted_proxy = resolve(
        proxy_url, getattr(existing, "encrypted_proxy_url", None),
        clear_proxy_url, validate_proxy_url,
    )

    if auto_login_enabled is not None:
        enabled = bool(auto_login_enabled)
    else:
        enabled = bool(getattr(existing, "auto_login_enabled", False))
    if clear_pin or clear_totp_secret:
        enabled = False
    if enabled and not (encrypted_pin and encrypted_totp):
        raise AutoLoginConfigError(
            "Auto-login requires both the Upstox PIN and the "
            "TOTP secret/setup key to be saved first."
        )
    return {
        "auto_login_enabled": enabled,
        "encrypted_pin": encrypted_pin,
        "encrypted_totp_secret": encrypted_totp,
        "encrypted_proxy_url": encrypted_proxy,
    }


# ---------------------------------------------------------------------------
# TOTP (RFC 4226 / RFC 6238, stdlib only)
# ---------------------------------------------------------------------------


def decode_totp_secret(secret: str) -> bytes:
    """Decode a base32 TOTP secret, tolerating spaces/case/missing padding."""
    normalized = re.sub(r"[\s-]+", "", secret or "").upper()
    if not normalized:
        raise AutoLoginConfigError("TOTP secret is not configured")
    # Authenticator setup keys are base32; some providers show hex instead.
    if re.fullmatch(r"[0-9A-F]+", normalized) and len(normalized) % 2 == 0 \
            and not re.fullmatch(r"[A-Z2-7]+", normalized):
        try:
            return bytes.fromhex(normalized)
        except ValueError:
            pass
    padding = (-len(normalized)) % 8
    try:
        return base64.b32decode(normalized + ("=" * padding))
    except (binascii.Error, ValueError) as exc:
        raise AutoLoginConfigError(
            "TOTP secret is not a valid base32 authenticator setup key"
        ) from exc


def hotp(secret_bytes: bytes, counter: int, digits: int = 6) -> str:
    digest = hmac.new(
        secret_bytes, struct.pack(">Q", counter), hashlib.sha1
    ).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10 ** digits)).zfill(digits)


def generate_totp(
    secret: str,
    *,
    timestamp: float | None = None,
    digits: int = 6,
    period: int = 30,
) -> str:
    """Generate the current 6-digit TOTP for an authenticator secret."""
    ts = time.time() if timestamp is None else timestamp
    return hotp(decode_totp_secret(secret), int(ts // period), digits=digits)


def seconds_until_next_totp_window(timestamp: float, period: int = 30) -> float:
    """Seconds until the next TOTP window (plus a small safety margin)."""
    return period - (timestamp % period) + 1.0


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def token_still_valid(updated_at: datetime | None, now: datetime) -> bool:
    """True when a token stored at ``updated_at`` is usable at ``now``.

    Upstox tokens expire at 03:30 IST the day after issue, so only a token
    stored today at/after 03:30 IST is still valid later today.
    """
    if updated_at is None:
        return False
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    stored_ist = updated_at.astimezone(IST)
    now_ist = now.astimezone(IST)
    return stored_ist.date() == now_ist.date() and stored_ist.time() >= TOKEN_EXPIRY_TIME


# ---------------------------------------------------------------------------
# Token request with bounded, classification-aware retries (sync; run in a
# thread from async code so the event loop is never blocked)
# ---------------------------------------------------------------------------


def request_token_with_retries(
    attempt_fn: Callable[[str], dict],
    *,
    totp_secret: str,
    max_attempts: int = MAX_ATTEMPTS,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict, int]:
    """Call ``attempt_fn(totp)`` until success or a non-retryable failure.

    Retries wait for the next TOTP window so a code is never reused.
    Returns ``(attempt_result, attempts_made)``.
    """
    attempts = 0
    last: dict = {"access_token": None, "error": "no attempt made", "retryable": False}
    while attempts < max_attempts:
        attempts += 1
        totp = generate_totp(totp_secret, timestamp=now_fn())
        last = attempt_fn(totp)
        if last.get("access_token") or not last.get("retryable"):
            return last, attempts
        if attempts < max_attempts:
            sleep_fn(seconds_until_next_totp_window(now_fn()))
    return last, attempts


def error_category(status_code: int | None, error: str | None) -> str:
    if status_code is None:
        return "network_error"
    if status_code in {400, 401, 403}:
        return "credential_rejected"
    if status_code == 429:
        return "rate_limited"
    if status_code >= 500:
        return "broker_unavailable"
    return "broker_error"


# ---------------------------------------------------------------------------
# Alerts (redacted; webhook only — this codebase has no SMTP sender)
# ---------------------------------------------------------------------------


def send_alert(
    settings: AutoLoginSettings,
    result: AutoLoginResult,
    *,
    opener: Callable[..., Any] = urlopen,
) -> bool:
    """POST a redacted per-user result summary to ALERT_WEBHOOK_URL."""
    if not settings.alert_webhook_url:
        return False
    payload = {
        "event": "upstox_auto_login",
        "user_id": result.user_id,
        "username": result.username,
        "status": result.status,
        "attempts": result.attempts,
        "error_category": result.error_category,
        "verified": result.verified,
        "time_ist": datetime.now(IST).isoformat(timespec="seconds"),
    }
    try:
        request = Request(
            settings.alert_webhook_url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener(request, timeout=10) as response:
            return 200 <= response.status < 300
    except Exception:
        # Never log the webhook URL (it may embed a token).
        logger.warning("Upstox auto-login alert webhook delivery failed")
        return False


# ---------------------------------------------------------------------------
# Database target selection, locking, persistence (lazy heavy imports)
# ---------------------------------------------------------------------------


async def select_targets(
    db: Any, selector: str = ""
) -> list[AutoLoginTarget]:
    """All users with Upstox auto-login enabled (optionally one selector).

    Selector matches user id, username, or email (CLI --user-id/--user).
    A selector that matches a user whose auto-login is disabled returns
    no target for them — the CLI reports that clearly.
    """
    from sqlalchemy import or_, select

    from backend.models.auth import BrokerAuth
    from backend.models.broker_config import BrokerConfig
    from backend.models.user import User
    from backend.security import decrypt_value

    stmt = (
        select(User, BrokerConfig)
        .join(BrokerConfig, BrokerConfig.user_id == User.id)
        .where(
            BrokerConfig.broker_name == BROKER_NAME,
            BrokerConfig.auto_login_enabled.is_(True),
        )
        .order_by(User.id)
    )
    if selector:
        conditions = [User.username == selector, User.email == selector]
        if selector.isdigit():
            conditions.append(User.id == int(selector))
        stmt = stmt.where(or_(*conditions))

    rows = (await db.execute(stmt)).all()
    targets: list[AutoLoginTarget] = []
    for user, cfg in rows:
        auth = (await db.execute(
            select(BrokerAuth).where(
                BrokerAuth.user_id == user.id,
                BrokerAuth.broker_name == BROKER_NAME,
            )
        )).scalar_one_or_none()
        other_active = (await db.execute(
            select(BrokerConfig.id).where(
                BrokerConfig.user_id == user.id,
                BrokerConfig.broker_name != BROKER_NAME,
                BrokerConfig.is_active.is_(True),
            )
        )).first() is not None

        def _dec(value: str | None) -> str:
            # A decrypt failure for one user must not stop the others:
            # empty values fail that user's validation instead.
            if not value:
                return ""
            try:
                return decrypt_value(value)
            except Exception:
                logger.error(
                    "Auto-login credential decrypt failed user=%s",
                    user.username,
                )
                return ""

        targets.append(AutoLoginTarget(
            user_id=user.id,
            username=user.username,
            api_key=_dec(cfg.api_key),
            pin=_dec(cfg.encrypted_pin),
            totp_secret=_dec(cfg.encrypted_totp_secret),
            proxy_url=_dec(cfg.encrypted_proxy_url),
            config_is_active=bool(cfg.is_active),
            other_broker_active=other_active,
            existing_token_updated_at=auth.updated_at if auth else None,
            existing_token_revoked=bool(auth.is_revoked) if auth else True,
        ))
    return targets


@asynccontextmanager
async def advisory_lock(db: Any, key_name: str = "upstox_auto_login"):
    """Postgres advisory lock so web + cron cannot log in concurrently.

    Yields True when the lock is held (or locking is not applicable, e.g.
    SQLite/tests), False when another run already holds it. Use a
    per-user key_name for per-user locking.
    """
    bind = None
    get_bind = getattr(db, "get_bind", None)
    if callable(get_bind):
        try:
            bind = get_bind()
        except Exception:
            bind = None
    dialect = getattr(getattr(bind, "dialect", None), "name", None)
    if dialect != "postgresql" or bind is None or not hasattr(bind, "connect"):
        yield True
        return

    from sqlalchemy import text

    key = int.from_bytes(
        hashlib.sha256(key_name.encode()).digest()[:8], "big", signed=True
    )
    async with bind.connect() as conn:
        acquired = bool(
            (await conn.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
            )).scalar()
        )
        try:
            yield acquired
        finally:
            if acquired:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": key}
                )
                await conn.commit()


async def _default_persist(db: Any, **kwargs: Any) -> None:
    from backend.services.broker_auth_service import persist_broker_token

    await persist_broker_token(db, **kwargs)


async def _default_record_failure(db: Any, **kwargs: Any) -> None:
    from backend.services.broker_auth_service import record_login_failure

    await record_login_failure(db, **kwargs)


def _global_proxy_configured() -> bool:
    from backend.utils.outbound_proxy import quotaguard_proxy_url

    return quotaguard_proxy_url() is not None


def _client_for_target(target: AutoLoginTarget):
    """(client, close_when_done). Per-user proxy gets its own client."""
    if target.proxy_url:
        from backend.utils.httpx_client import make_httpx_client

        return make_httpx_client(target.proxy_url), True
    from backend.utils.httpx_client import get_httpx_client

    return get_httpx_client(), False


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _run_for_target(
    db: Any,
    settings: AutoLoginSettings,
    target: AutoLoginTarget,
    *,
    force: bool,
    dry_run: bool,
    start_master_contract: bool,
    now: datetime,
    global_proxy_configured: bool,
    attempt_fn: Callable[[AutoLoginTarget, str], dict] | None,
    verify_fn: Callable[[AutoLoginTarget, str], dict] | None,
    persist_fn: Callable[..., Any] | None,
    record_failure_fn: Callable[..., Any] | None,
    now_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> AutoLoginResult:
    base = {"user_id": target.user_id, "username": target.username}
    try:
        target.validate(
            global_proxy_configured=global_proxy_configured,
            require_proxy=settings.require_proxy,
        )
    except AutoLoginConfigError as exc:
        return AutoLoginResult(
            status="failed", error_category="config_error",
            message=str(exc), **base,
        )

    if dry_run:
        generate_totp(target.totp_secret, timestamp=now_fn())
        return AutoLoginResult(
            status="dry_run",
            message="PIN/TOTP/proxy configuration is valid", **base,
        )

    if (
        not force
        and not target.existing_token_revoked
        and token_still_valid(target.existing_token_updated_at, now)
    ):
        return AutoLoginResult(
            status="skipped",
            message="Today's Upstox token is already stored; skipping", **base,
        )

    async with advisory_lock(db, f"upstox_auto_login:{target.user_id}") as acquired:
        if not acquired:
            return AutoLoginResult(
                status="skipped",
                message="Another auto-login run for this user is in progress",
                **base,
            )

        http_client = None
        close_client = False
        try:
            if attempt_fn is None:
                http_client, close_client = _client_for_target(target)
                from backend.broker.upstox.api.auth_api import request_totp_token

                def attempt_fn(tgt: AutoLoginTarget, totp: str) -> dict:  # noqa: F811
                    return request_totp_token(
                        http_client, tgt.api_key, tgt.pin, totp
                    )

            attempt, attempts = await asyncio.to_thread(
                request_token_with_retries,
                lambda totp: attempt_fn(target, totp),
                totp_secret=target.totp_secret,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
            )

            secrets = (target.pin, target.totp_secret, target.api_key,
                       target.proxy_url)
            access_token = attempt.get("access_token")
            if not access_token:
                category = error_category(
                    attempt.get("status_code"), attempt.get("error")
                )
                message = redact_secrets(
                    str(attempt.get("error") or "Upstox TOTP login failed"),
                    secrets,
                )[:255]
                logger.error(
                    "Upstox auto-login failed user=%s category=%s attempts=%d",
                    target.username, category, attempts,
                )
                try:
                    await (record_failure_fn or _default_record_failure)(
                        db,
                        username=target.username,
                        broker_name=BROKER_NAME,
                        login_type=LOGIN_TYPE,
                        failure_reason=f"{category}: {message}",
                        ip_address="auto-login",
                    )
                except Exception:
                    logger.warning(
                        "Recording auto-login failure raised", exc_info=True
                    )
                return AutoLoginResult(
                    status="failed", attempts=attempts,
                    error_category=category, message=message, **base,
                )

            if verify_fn is None:
                if http_client is None:
                    http_client, close_client = _client_for_target(target)
                from backend.broker.upstox.api.auth_api import verify_access_token

                def verify_fn(tgt: AutoLoginTarget, token: str) -> dict:  # noqa: F811
                    return verify_access_token(http_client, token)

            verification = await asyncio.to_thread(
                verify_fn, target, access_token
            )
            verified = bool(verification.get("ok"))

            await (persist_fn or _default_persist)(
                db,
                user_id=target.user_id,
                username=target.username,
                broker_name=BROKER_NAME,
                access_token=access_token,
                login_type=LOGIN_TYPE,
                ip_address="auto-login",
                broker_user_id=attempt.get("broker_user_id"),
                start_master_contract=start_master_contract,
                activate_broker=target.activate_broker,
            )

            if not verified and verification.get("status_code") == 401:
                return AutoLoginResult(
                    status="failed", attempts=attempts,
                    error_category="verification_failed",
                    message="Token issued but profile verification returned 401",
                    verified=False, **base,
                )

            logger.info(
                "Upstox auto-login succeeded user=%s attempts=%d verified=%s",
                target.username, attempts, verified,
            )
            return AutoLoginResult(
                status="success", attempts=attempts,
                message="Upstox token generated and stored"
                + ("" if verified else " (profile verification inconclusive)"),
                verified=verified, **base,
            )
        finally:
            if close_client and http_client is not None:
                http_client.close()


async def run_auto_login(
    db: Any,
    settings: AutoLoginSettings,
    *,
    selector: str = "",
    force: bool = False,
    dry_run: bool = False,
    start_master_contract: bool = True,
    now: datetime | None = None,
    attempt_fn: Callable[[AutoLoginTarget, str], dict] | None = None,
    verify_fn: Callable[[AutoLoginTarget, str], dict] | None = None,
    select_targets_fn: Callable[..., Any] | None = None,
    persist_fn: Callable[..., Any] | None = None,
    record_failure_fn: Callable[..., Any] | None = None,
    alert_fn: Callable[..., Any] | None = None,
    global_proxy_configured: bool | None = None,
    inter_user_delay: float = INTER_USER_DELAY_SECONDS,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> AutoLoginSummary:
    """Log in every auto-login-enabled Upstox user, sequentially.

    One user's failure never stops the others. Never places orders.
    Aggregate status: success (all ok, >=1 success/dry-run), partial
    (some failed), failed (all failed / config error), skipped (nothing
    to do), disabled (master kill switch off; dry-run still allowed).
    """
    now = now or datetime.now(timezone.utc)
    alert = alert_fn or (lambda result: send_alert(settings, result))

    if not settings.enabled and not dry_run:
        return AutoLoginSummary(
            status="disabled",
            message="UPSTOX_AUTO_LOGIN_ENABLED is false (master kill switch on)",
        )

    if global_proxy_configured is None:
        global_proxy_configured = _global_proxy_configured()

    async with advisory_lock(db) as acquired:
        if not acquired:
            return AutoLoginSummary(
                status="skipped",
                message="Another auto-login run is already in progress",
            )

        targets = await (select_targets_fn or select_targets)(db, selector)
        if not targets:
            return AutoLoginSummary(
                status="skipped",
                message=(
                    "No user has Upstox auto-login enabled"
                    + (f" matching selector {selector!r}" if selector else "")
                ),
            )

        results: list[AutoLoginResult] = []
        master_contract_started = False
        for index, target in enumerate(targets):
            if index and inter_user_delay > 0 and not dry_run:
                await asyncio.sleep(inter_user_delay)
            try:
                result = await _run_for_target(
                    db, settings, target,
                    force=force, dry_run=dry_run,
                    # Master contracts are per-broker, not per-user:
                    # refresh once per run, on the first success.
                    start_master_contract=(
                        start_master_contract and not master_contract_started
                    ),
                    now=now,
                    global_proxy_configured=global_proxy_configured,
                    attempt_fn=attempt_fn, verify_fn=verify_fn,
                    persist_fn=persist_fn,
                    record_failure_fn=record_failure_fn,
                    now_fn=now_fn, sleep_fn=sleep_fn,
                )
            except Exception:
                # Isolation: an unexpected error for one user (DB, decrypt,
                # client construction) must not stop the remaining users.
                logger.exception(
                    "Upstox auto-login raised for user=%s", target.username
                )
                result = AutoLoginResult(
                    status="failed", error_category="internal_error",
                    message="Unexpected error during auto-login (see logs)",
                    user_id=target.user_id, username=target.username,
                )
            if result.status == "success":
                master_contract_started = True
            results.append(result)
            if result.status in {"success", "failed"} and not dry_run:
                try:
                    await asyncio.to_thread(alert, result)
                except Exception:
                    logger.warning("Upstox auto-login alert failed", exc_info=True)

    failed = [r for r in results if r.status == "failed"]
    if dry_run:
        status = "failed" if failed and len(failed) == len(results) else (
            "partial" if failed else "dry_run"
        )
    elif failed and len(failed) == len(results):
        status = "failed"
    elif failed:
        status = "partial"
    elif any(r.status == "success" for r in results):
        status = "success"
    else:
        status = "skipped"
    return AutoLoginSummary(
        status=status,
        results=results,
        message=(
            f"{len(results)} user(s): "
            f"{sum(r.status == 'success' for r in results)} success, "
            f"{sum(r.status == 'skipped' for r in results)} skipped, "
            f"{len(failed)} failed"
        ),
    )


async def scheduled_auto_login() -> AutoLoginSummary:
    """APScheduler entrypoint: open a session and run with env settings."""
    from backend.config import get_settings
    from backend.database import async_session

    settings = AutoLoginSettings.from_settings(get_settings())
    async with async_session() as db:
        summary = await run_auto_login(db, settings)
    logger.info(
        "Scheduled Upstox auto-login finished status=%s users=%d failed=%d",
        summary.status, len(summary.results), summary.count("failed"),
    )
    return summary


def register_auto_login_job(scheduler: Any, settings: AutoLoginSettings) -> bool:
    """Register the Mon-Fri 08:50 IST job when enabled. Returns registered."""
    if not settings.enabled:
        logger.info("Upstox auto-login disabled; scheduler job not registered")
        return False
    from apscheduler.triggers.cron import CronTrigger

    scheduler.add_job(
        scheduled_auto_login,
        CronTrigger(
            day_of_week="mon-fri",
            hour=SCHEDULE_HOUR,
            minute=SCHEDULE_MINUTE,
            timezone="Asia/Kolkata",
        ),
        id="upstox-auto-login",
        replace_existing=True,
        # If the free Render instance wakes a few minutes late, still run.
        misfire_grace_time=900,
        coalesce=True,
        max_instances=1,
    )
    logger.info(
        "Upstox auto-login scheduled Mon-Fri %02d:%02d Asia/Kolkata",
        SCHEDULE_HOUR, SCHEDULE_MINUTE,
    )
    return True
