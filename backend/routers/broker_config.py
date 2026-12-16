import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from backend.dependencies import get_db, get_current_user
from backend.models.user import User
from backend.models.broker_config import BrokerConfig
from backend.schemas.broker import BrokerConfigCreate, BrokerConfigResponse, BrokerListItem
from backend.security import encrypt_value, decrypt_value
from backend.services.upstox_auto_login import (
    AutoLoginConfigError,
    resolve_auto_login_values,
)
from backend.utils.plugin_loader import get_all_plugins

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/web/broker", tags=["broker-config"])


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 6:
        return "***"
    return value[:3] + "***" + value[-3:]


@router.get("/list", response_model=list[BrokerListItem])
async def list_brokers(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    plugins = get_all_plugins()
    result = await db.execute(
        select(BrokerConfig).where(BrokerConfig.user_id == user.id)
    )
    configs = {c.broker_name: c for c in result.scalars().all()}

    brokers = []
    for name, info in plugins.items():
        cfg = configs.get(name)
        brokers.append(BrokerListItem(
            name=name,
            display_name=info.get("display_name", name),
            supported_exchanges=info.get("supported_exchanges", []),
            is_configured=cfg is not None,
            is_active=cfg.is_active if cfg else False,
            oauth_type=info.get("oauth_type", ""),
            auto_login_enabled=bool(cfg.auto_login_enabled) if cfg else False,
        ))
    return brokers


@router.get("/credentials/{broker_name}", response_model=BrokerConfigResponse)
async def get_broker_credentials(
    broker_name: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(BrokerConfig).where(
            BrokerConfig.user_id == user.id,
            BrokerConfig.broker_name == broker_name,
        )
    )
    config = result.scalar_one_or_none()
    if not config:
        raise HTTPException(status_code=404, detail="Broker not configured")

    extra = config.extra_config or {}
    client_id = extra.get("client_id") or None

    return BrokerConfigResponse(
        broker_name=config.broker_name,
        api_key_masked=_mask(decrypt_value(config.api_key)),
        api_secret_masked=_mask(decrypt_value(config.api_secret)) if config.api_secret else "",
        redirect_url=config.redirect_url,
        is_active=config.is_active,
        client_id=client_id,
        auto_login_enabled=bool(config.auto_login_enabled),
        has_pin=bool(config.encrypted_pin),
        has_totp_secret=bool(config.encrypted_totp_secret),
        has_proxy_url=bool(config.encrypted_proxy_url),
    )



def apply_auto_login_fields(data: BrokerConfigCreate, existing) -> dict:
    """HTTP wrapper around resolve_auto_login_values (see service)."""
    try:
        return resolve_auto_login_values(
            broker_name=data.broker_name,
            pin=data.pin,
            totp_secret=data.totp_secret,
            proxy_url=data.proxy_url,
            auto_login_enabled=data.auto_login_enabled,
            clear_pin=data.clear_pin,
            clear_totp_secret=data.clear_totp_secret,
            clear_proxy_url=data.clear_proxy_url,
            existing=existing,
            encrypt_fn=encrypt_value,
        )
    except AutoLoginConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/credentials")
async def save_broker_credentials(
    data: BrokerConfigCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    plugins = get_all_plugins()
    if data.broker_name not in plugins:
        raise HTTPException(status_code=400, detail=f"Unknown broker: {data.broker_name}")

    plugin = plugins[data.broker_name]
    oauth_type = plugin.get("oauth_type", "")
    needs_secret = oauth_type not in ("credentials",)

    result = await db.execute(
        select(BrokerConfig).where(
            BrokerConfig.user_id == user.id,
            BrokerConfig.broker_name == data.broker_name,
        )
    )
    existing = result.scalar_one_or_none()

    # Empty inputs on update are treated as "keep existing" so a user can
    # tweak (say) redirect_url without re-typing the secret. We only require
    # non-empty key/secret on first-time setup.
    if not existing:
        if not data.api_key:
            raise HTTPException(status_code=400, detail="API Key is required.")
        if needs_secret and not data.api_secret:
            raise HTTPException(status_code=400, detail="API Secret is required.")

    final_client_id = data.client_id or (
        (existing.extra_config or {}).get("client_id") if existing else None
    )
    if data.broker_name == "dhan" and not final_client_id:
        raise HTTPException(status_code=400, detail="Dhan requires a Client ID.")

    auto_login_values = apply_auto_login_fields(data, existing)

    if existing:
        if data.api_key:
            existing.api_key = encrypt_value(data.api_key)
        if data.api_secret:
            existing.api_secret = encrypt_value(data.api_secret)
        if data.redirect_url:
            existing.redirect_url = data.redirect_url
        extra = dict(existing.extra_config or {})
        if data.client_id:
            extra["client_id"] = data.client_id
        existing.extra_config = extra
        for key, value in auto_login_values.items():
            setattr(existing, key, value)
        # SQLAlchemy doesn't auto-detect mutations to JSONB dicts.
        flag_modified(existing, "extra_config")
    else:
        extra = {"client_id": data.client_id} if data.client_id else {}
        db.add(BrokerConfig(
            user_id=user.id,
            broker_name=data.broker_name,
            api_key=encrypt_value(data.api_key),
            api_secret=encrypt_value(data.api_secret) if data.api_secret else "",
            redirect_url=data.redirect_url or "",
            is_active=False,
            extra_config=extra,
            **auto_login_values,
        ))

    await db.commit()
    logger.info("Broker credentials saved for %s by user %s", data.broker_name, user.username)
    return {"status": "success", "message": f"Broker credentials for {data.broker_name} saved."}
