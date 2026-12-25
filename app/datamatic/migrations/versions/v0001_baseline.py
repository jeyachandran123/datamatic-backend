"""Baseline: Datamatic's schema exists and the target was bootstrapped.

Revision ID: 0001_baseline
Revises: (none)

The baseline creates no business table (none exist before later phases). It
refuses to run unless bootstrap has installed the ``vector`` extension, and it
marks the ``datamatic`` schema as migrated. Downgrading removes only that mark:
the extension belongs to bootstrap and is never dropped by a migration.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    vector = bind.execute(
        text("SELECT extversion FROM pg_catalog.pg_extension WHERE extname = 'vector'")
    ).scalar()
    if vector is None:
        raise RuntimeError("The target is not bootstrapped: the vector extension is missing.")
    op.execute("COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (baseline 0001)'")


def downgrade() -> None:
    op.execute("COMMENT ON SCHEMA datamatic IS NULL")
