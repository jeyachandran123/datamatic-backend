"""Alembic environment: online only, on a connection the migrate command opened and verified."""

from __future__ import annotations

from alembic import context

from app.datamatic.db import SCHEMA

connection = context.config.attributes.get("connection")
if connection is None or context.is_offline_mode():
    raise RuntimeError("Run migrations with `python -m app.datamatic.db migrate` only.")

context.configure(
    connection=connection,
    target_metadata=None,
    version_table_schema=SCHEMA,
)
with context.begin_transaction():
    context.run_migrations()
