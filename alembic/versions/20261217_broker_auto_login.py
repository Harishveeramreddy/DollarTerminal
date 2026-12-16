"""Per-user Upstox TOTP auto-login columns on broker_configs.

Multi-user: each user opts in from Broker Configuration and supplies
their own PIN + TOTP secret (+ optional static-IP proxy URL). Values are
stored Fernet-encrypted, like api_key/api_secret.

* ``auto_login_enabled``    BOOLEAN NOT NULL DEFAULT false
* ``encrypted_pin``         TEXT NULL
* ``encrypted_totp_secret`` TEXT NULL
* ``encrypted_proxy_url``   TEXT NULL

Existing rows default to auto-login off with no credentials, preserving
current behaviour. The startup micro-migrations in
backend/utils/schema_migrations.py add the same columns idempotently for
deployments that rely on create_all instead of Alembic.

Revision ID: 20261217_broker_auto_login
Revises: 20260513_signal_mode
Create Date: 2026-12-17
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20261217_broker_auto_login"
down_revision: Union[str, None] = "20260513_signal_mode"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = {
    "auto_login_enabled": sa.Column(
        "auto_login_enabled", sa.Boolean(),
        nullable=False, server_default=sa.false(),
    ),
    "encrypted_pin": sa.Column("encrypted_pin", sa.Text(), nullable=True),
    "encrypted_totp_secret": sa.Column(
        "encrypted_totp_secret", sa.Text(), nullable=True
    ),
    "encrypted_proxy_url": sa.Column(
        "encrypted_proxy_url", sa.Text(), nullable=True
    ),
}


def _column_exists(table: str, column: str) -> bool:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if table not in insp.get_table_names():
        return False
    return column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    for name, column in _COLUMNS.items():
        if not _column_exists("broker_configs", name):
            op.add_column("broker_configs", column)


def downgrade() -> None:
    for name in reversed(list(_COLUMNS)):
        if _column_exists("broker_configs", name):
            op.drop_column("broker_configs", name)
