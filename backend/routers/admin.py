"""Platform admin panel — username harish only."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.admin_access import (
    ADMIN_USERNAME,
    get_strategy_manage_allowed,
    is_platform_admin,
    require_platform_admin,
    set_strategy_manage_allowed,
)
from backend.dependencies import get_db, invalidate_user_cache
from backend.models.audit import ActiveSession, LoginAttempt
from backend.models.auth import ApiKey, BrokerAuth
from backend.models.broker_config import BrokerConfig
from backend.models.strategy_module import SmStrategy, SmStrategyOrder, SmStrategyRun
from backend.models.user import User
from backend.security import hash_password

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/web/admin", tags=["admin"])


class StrategyManagePayload(BaseModel):
    allowed: bool


class PasswordPayload(BaseModel):
    password: str = Field(min_length=8, max_length=128)


class ActivePayload(BaseModel):
    is_active: bool


async def _target_user(db: AsyncSession, user_id: int) -> User:
    row = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="User not found")
    if is_platform_admin(row):
        raise HTTPException(status_code=400, detail="Cannot modify the platform admin account")
    return row


async def _revoke_sessions(db: AsyncSession, user_id: int) -> None:
    await db.execute(delete(ActiveSession).where(ActiveSession.user_id == user_id))
    await invalidate_user_cache(user_id)


@router.get("/settings")
async def admin_settings(
    _admin: User = Depends(require_platform_admin),
    db: AsyncSession = Depends(get_db),
):
    return {
        "strategy_manage_allowed": await get_strategy_manage_allowed(db),
        "admin_username": ADMIN_USERNAME,
    }


@router.put("/settings/strategy-manage")
async def update_strategy_manage(
    payload: StrategyManagePayload,
    admin: User = Depends(require_platform_admin),
    db: AsyncSession = Depends(get_db),
):
    allowed = await set_strategy_manage_allowed(db, payload.allowed)
    logger.info(
        "Admin %s set non-admin strategy manage to %s",
        admin.username,
        allowed,
    )
    return {"strategy_manage_allowed": allowed}


@router.get("/users")
async def list_users(
    _admin: User = Depends(require_platform_admin),
    db: AsyncSession = Depends(get_db),
):
    users = (await db.execute(select(User).order_by(User.id.asc()))).scalars().all()
    if not users:
        return {"users": []}

    ids = [u.id for u in users]
    names = [u.username for u in users]

    strategy_counts = {
        uid: int(count)
        for uid, count in (
            await db.execute(
                select(SmStrategy.user_id, func.count())
                .where(SmStrategy.user_id.in_(ids))
                .group_by(SmStrategy.user_id)
            )
        ).all()
    }
    running_counts = {
        uid: int(count)
        for uid, count in (
            await db.execute(
                select(SmStrategy.user_id, func.count())
                .where(SmStrategy.user_id.in_(ids), SmStrategy.status == "running")
                .group_by(SmStrategy.user_id)
            )
        ).all()
    }
    last_logins = {
        username: ts
        for username, ts in (
            await db.execute(
                select(LoginAttempt.username, func.max(LoginAttempt.created_at))
                .where(
                    LoginAttempt.username.in_(names),
                    LoginAttempt.status == "success",
                )
                .group_by(LoginAttempt.username)
            )
        ).all()
    }
    session_counts = {
        uid: int(count)
        for uid, count in (
            await db.execute(
                select(ActiveSession.user_id, func.count())
                .where(ActiveSession.user_id.in_(ids))
                .group_by(ActiveSession.user_id)
            )
        ).all()
    }

    return {
        "users": [
            {
                "id": u.id,
                "username": u.username,
                "email": u.email,
                "is_admin": bool(u.is_admin),
                "is_platform_admin": is_platform_admin(u),
                "is_active": bool(u.is_active),
                "created_at": u.created_at.isoformat() if u.created_at else None,
                "strategy_count": strategy_counts.get(u.id, 0),
                "running_count": running_counts.get(u.id, 0),
                "active_sessions": session_counts.get(u.id, 0),
                "last_login_at": last_logins.get(u.username).isoformat()
                if last_logins.get(u.username)
                else None,
            }
            for u in users
        ]
    }


@router.patch("/users/{user_id}/active")
async def set_user_active(
    user_id: int,
    payload: ActivePayload,
    admin: User = Depends(require_platform_admin),
    db: AsyncSession = Depends(get_db),
):
    target = await _target_user(db, user_id)
    target.is_active = payload.is_active
    if not payload.is_active:
        await _revoke_sessions(db, target.id)
    await db.commit()
    logger.info(
        "Admin %s set user %s is_active=%s",
        admin.username,
        target.username,
        payload.is_active,
    )
    return {"id": target.id, "is_active": bool(target.is_active)}


@router.put("/users/{user_id}/password")
async def set_user_password(
    user_id: int,
    payload: PasswordPayload,
    admin: User = Depends(require_platform_admin),
    db: AsyncSession = Depends(get_db),
):
    target = await _target_user(db, user_id)
    target.password_hash = hash_password(payload.password)
    await _revoke_sessions(db, target.id)
    await db.commit()
    logger.info("Admin %s reset password for user %s", admin.username, target.username)
    return {"status": "success", "message": "Password updated. Existing sessions were signed out."}


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: int,
    admin: User = Depends(require_platform_admin),
    db: AsyncSession = Depends(get_db),
):
    target = await _target_user(db, user_id)
    username = target.username
    await db.execute(delete(ActiveSession).where(ActiveSession.user_id == target.id))
    await db.execute(delete(BrokerAuth).where(BrokerAuth.user_id == target.id))
    await db.execute(delete(BrokerConfig).where(BrokerConfig.user_id == target.id))
    await db.execute(delete(ApiKey).where(ApiKey.user_id == target.id))
    await db.delete(target)
    await db.commit()
    await invalidate_user_cache(user_id)
    logger.info("Admin %s deleted user %s (id=%s)", admin.username, username, user_id)
    return {"status": "success", "message": f"Deleted {username}"}


@router.get("/users/{user_id}/analytics")
async def user_analytics(
    user_id: int,
    _admin: User = Depends(require_platform_admin),
    db: AsyncSession = Depends(get_db),
):
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    strategy_count = int(
        (
            await db.execute(
                select(func.count()).select_from(SmStrategy).where(SmStrategy.user_id == user_id)
            )
        ).scalar()
        or 0
    )
    running_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(SmStrategy)
                .where(SmStrategy.user_id == user_id, SmStrategy.status == "running")
            )
        ).scalar()
        or 0
    )
    run_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(SmStrategyRun)
                .join(SmStrategy, SmStrategyRun.strategy_id == SmStrategy.id)
                .where(SmStrategy.user_id == user_id)
            )
        ).scalar()
        or 0
    )
    realized = (
        await db.execute(
            select(func.coalesce(func.sum(SmStrategyRun.pnl_realized), 0))
            .select_from(SmStrategyRun)
            .join(SmStrategy, SmStrategyRun.strategy_id == SmStrategy.id)
            .where(SmStrategy.user_id == user_id)
        )
    ).scalar()
    order_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(SmStrategyOrder)
                .join(SmStrategyRun, SmStrategyOrder.run_id == SmStrategyRun.id)
                .join(SmStrategy, SmStrategyRun.strategy_id == SmStrategy.id)
                .where(SmStrategy.user_id == user_id)
            )
        ).scalar()
        or 0
    )
    login_ok = int(
        (
            await db.execute(
                select(func.count())
                .select_from(LoginAttempt)
                .where(LoginAttempt.username == user.username, LoginAttempt.status == "success")
            )
        ).scalar()
        or 0
    )
    login_fail = int(
        (
            await db.execute(
                select(func.count())
                .select_from(LoginAttempt)
                .where(LoginAttempt.username == user.username, LoginAttempt.status == "failed")
            )
        ).scalar()
        or 0
    )
    last_login = (
        await db.execute(
            select(func.max(LoginAttempt.created_at)).where(
                LoginAttempt.username == user.username,
                LoginAttempt.status == "success",
            )
        )
    ).scalar()
    last_seen = (
        await db.execute(
            select(func.max(ActiveSession.last_seen)).where(ActiveSession.user_id == user_id)
        )
    ).scalar()
    strategies = (
        await db.execute(
            select(SmStrategy)
            .where(SmStrategy.user_id == user_id)
            .order_by(SmStrategy.updated_at.desc())
        )
    ).scalars().all()

    return {
        "user": {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "is_active": bool(user.is_active),
            "created_at": user.created_at.isoformat() if user.created_at else None,
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "strategy_count": strategy_count,
        "running_count": running_count,
        "run_count": run_count,
        "order_count": order_count,
        "realized_pnl": float(realized or 0),
        "login_success_count": login_ok,
        "login_failed_count": login_fail,
        "last_login_at": last_login.isoformat() if last_login else None,
        "last_seen_at": last_seen.isoformat() if last_seen else None,
        "strategies": [
            {
                "id": s.id,
                "name": s.name,
                "status": s.status,
                "kind": s.strategy_kind,
                "underlying": s.underlying,
                "live_enabled": bool(s.live_enabled),
                "updated_at": s.updated_at.isoformat() if s.updated_at else None,
            }
            for s in strategies
        ],
    }
