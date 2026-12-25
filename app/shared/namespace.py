"""Datamatic runtime namespaces: one place that prefixes shared-service names.

Redis keys and queues, vector collections and cloud object keys all go through
here, so Datamatic data stays separate from any other product's even when a
service (a local Redis, a Chroma server, a bucket) is shared or mis-pointed.
The prefixes come from settings: ``datamatic:<env>:``, ``datamatic_<env>_`` and
``datamatic/<env>`` with ``<env>`` one of dev, test or prod.
"""

from __future__ import annotations

from app.config import get_settings


def redis_key(key: str) -> str:
    """``session:u:c`` → ``datamatic:dev:session:u:c``."""
    return f"{get_settings().redis_namespace}{key}"


def vector_collection(name: str) -> str:
    """``code_<repo>`` → ``datamatic_dev_code_<repo>`` (Chroma allows 63 characters)."""
    return f"{get_settings().vector_collection_prefix}{name}"


def storage_prefix(prefix: str) -> str:
    """``document_uploads`` → ``datamatic/dev/document_uploads`` for cloud buckets."""
    return f"{get_settings().storage_namespace}/{prefix.strip('/')}"


__all__ = ["redis_key", "storage_prefix", "vector_collection"]
