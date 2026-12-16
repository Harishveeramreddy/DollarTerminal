"""Shared broker-token persistence for manual OAuth and auto-login.

Both login paths must store the token the same way: Fernet-encrypted in
``BrokerAuth``, mark that broker active, write a ``LoginAttempt`` audit row,
invalidate cached broker context (the old token is revoked when a new one is
issued), and refresh master contracts.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from threading import Thread

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.audit import LoginAttempt
from backend.models.auth import BrokerAuth
from backend.models.broker_config import BrokerConfig
from backend.security import encrypt_value

logger = logging.getLogger(__name__)


def start_master_contract_download(broker_name: str, auth_token: str) -> None:
    """Start master contract download in a background thread after login."""
    from backend.services.symbol_service import download_master_contracts
    from backend.services.master_contract_status import set_downloading, set_success, set_error

    def _background():
        try:
            set_downloading(broker_name)
            result = download_master_contracts(broker_name, auth_token=auth_token)
            logger.info("Master contract download result for %s: %s", broker_name, result)
            if result.get("status") == "running":
                return
            if result.get("status") == "success":
                set_success(broker_name, result.get("count", 0))
                # Reload symbol cache after successful download
                import asyncio
                from backend.broker.upstox.mapping.order_data import _load_symbol_cache
                asyncio.run(_load_symbol_cache())
            else:
                set_error(broker_name, result.get("message", "Unknown error"))
        except Exception as e:
            logger.error("Background master contract download failed for %s: %s", broker_name, e)
            set_error(broker_name, str(e))

    thread = Thread(target=_background, daemon=True)
    thread.start()


async def record_login_failure(
    db: AsyncSession,
    *,
    username: str,
    broker_name: str,
    login_type: str,
    failure_reason: str | None,
    ip_address: str = "unknown",
) -> None:
    """Write a failed-login audit row. Caller supplies a redacted reason."""
    db.add(LoginAttempt(
        username=username,
        ip_address=ip_address,
        status="failed",
        login_type=login_type,
        broker=broker_name,
        failure_reason=(failure_reason or "auth_failed")[:255],
    ))
    await db.commit()


async def persist_broker_token(
    db: AsyncSession,
    *,
    user_id: int,
    username: str,
    broker_name: str,
    access_token: str,
    login_type: str,
    ip_address: str = "unknown",
    broker_user_id: str | None = None,
    start_master_contract: bool = True,
    activate_broker: bool = True,
) -> None:
    """Upsert the encrypted broker token.

    Manual login marks this broker active (default). Auto-login passes
    activate_broker=False when the user has another broker active, so a
    background token refresh never silently switches their broker.
    """
    result = await db.execute(
        select(BrokerAuth).where(
            BrokerAuth.user_id == user_id,
            BrokerAuth.broker_name == broker_name,
        )
    )
    existing_auth = result.scalar_one_or_none()
    encrypted_token = encrypt_value(access_token)
    now = datetime.now(timezone.utc)

    if existing_auth:
        existing_auth.access_token = encrypted_token
        existing_auth.is_revoked = False
        existing_auth.updated_at = now
        if broker_user_id:
            existing_auth.broker_user_id = broker_user_id
    else:
        db.add(BrokerAuth(
            user_id=user_id,
            broker_name=broker_name,
            access_token=encrypted_token,
            broker_user_id=broker_user_id,
            is_revoked=False,
            updated_at=now,
        ))

    if activate_broker:
        result = await db.execute(
            select(BrokerConfig).where(BrokerConfig.user_id == user_id)
        )
        for cfg in result.scalars().all():
            cfg.is_active = (cfg.broker_name == broker_name)

    db.add(LoginAttempt(
        username=username,
        ip_address=ip_address,
        status="success",
        login_type=login_type,
        broker=broker_name,
    ))
    await db.commit()

    # A newly issued Upstox token revokes the previous one, so any cached
    # broker context holding the old token must not survive the rotation.
    try:
        from backend.dependencies import invalidate_user_cache

        await invalidate_user_cache(user_id)
    except Exception:
        logger.warning("Broker context cache invalidation failed after login", exc_info=True)

    if start_master_contract:
        start_master_contract_download(broker_name, access_token)
