"""Platform admin identity and strategy-manage gating.

The Admin Panel is reserved for username ``harish``. Other accounts may be
``is_admin`` (first-setup user) but they do not get this panel.
"""

from __future__ import annotations

from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.dependencies import get_current_user, get_db
from backend.models.settings import STRATEGY_MANAGE_KEY, AppSettings
from backend.models.user import User

ADMIN_USERNAME = "harish"


def is_platform_admin(user: User | None) -> bool:
    if user is None:
        return False
    return (user.username or "").strip().lower() == ADMIN_USERNAME


async def require_platform_admin(user: User = Depends(get_current_user)) -> User:
    if not is_platform_admin(user):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


async def get_strategy_manage_allowed(db: AsyncSession) -> bool:
    row = (
        await db.execute(select(AppSettings).where(AppSettings.key == STRATEGY_MANAGE_KEY))
    ).scalar_one_or_none()
    if row is None:
        return True
    return str(row.value).strip().lower() not in {"0", "false", "off", "no"}


async def set_strategy_manage_allowed(db: AsyncSession, allowed: bool) -> bool:
    value = "true" if allowed else "false"
    row = (
        await db.execute(select(AppSettings).where(AppSettings.key == STRATEGY_MANAGE_KEY))
    ).scalar_one_or_none()
    if row is None:
        db.add(AppSettings(key=STRATEGY_MANAGE_KEY, value=value))
    else:
        row.value = value
    await db.commit()
    return allowed


async def user_can_manage_strategies(user: User, db: AsyncSession) -> bool:
    if is_platform_admin(user):
        return True
    return await get_strategy_manage_allowed(db)


async def require_strategy_manage(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    if not await user_can_manage_strategies(user, db):
        raise HTTPException(
            status_code=403,
            detail="Strategy create, edit, and delete are disabled for this account",
        )
    return user
