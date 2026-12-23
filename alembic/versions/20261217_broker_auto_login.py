"""Placeholder for reverted broker auto-login revision.

Revision ID: 20261217_broker_auto_login
Revises: 20260513_signal_mode

The TOTP auto-login feature (PR #2) was deployed and its migration ran,
so production's alembic_version points at this revision. The feature was
then reverted (PR #3), which deleted this file, so every later deploy
failed at `alembic upgrade head` with "Can't locate revision".

This no-op file restores the revision to the chain so deploys can proceed.
It intentionally does not add or drop any columns: the auto-login columns
may still exist in the database and are harmless while unused.
"""
from typing import Sequence, Union

revision: str = "20261217_broker_auto_login"
down_revision: Union[str, None] = "20260513_signal_mode"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
