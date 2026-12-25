"""Settings of the workflow processes: ``DATAMATIC_WF_`` variables only, no dotenv file.

Secrets are read from files. Every peer address is checked against a fixed list of names, so
neither an editor of a workflow nor a stray variable can point a process somewhere else.
"""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.datamatic.settings import SettingsError

#: The only peers a workflow process may call, by service name.
PEERS = frozenset({"workflow-service", "workflow-gateway", "n8n", "provider-sim"})

#: The webhook addresses of the three workflows (``deploy/n8n/workflows``).
INTAKE_HOOK = "/webhook/datamatic-intake-v1"
DISPATCH_HOOK = "/webhook/datamatic-dispatch-v1"
RECEIPTS_HOOK = "/webhook/datamatic-receipts-v1"
HOOK_HEADER = "X-Datamatic-Hook"


class WorkflowSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DATAMATIC_WF_",
        env_file=None,
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,
    )

    env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    metrics_host: str = "127.0.0.1"
    metrics_port: int = 0

    db_host: str = ""
    db_port: int = 5432
    db_name: str = "datamatic"
    db_password_file: str = ""
    db_pool_size: int = 4

    service_url: str = "http://workflow-service:8090"
    gateway_url: str = "http://workflow-gateway:8091"
    engine_url: str = "http://n8n:5678"
    #: ``simulated``: the local synthetic provider. There is no other in this phase.
    provider: Literal["simulated"] = "simulated"
    provider_url: str = "http://provider-sim:8092"

    #: Directory with this process's own key files and tokens, and nobody else's.
    keys_dir: str = "/run/secrets"

    #: How long the provider may take to answer before the outcome counts as unknown.
    effect_timeout_seconds: float = 8.0
    #: How long the worker and gateway wait for a workflow to answer.
    engine_timeout_seconds: float = 15.0

    worker_id: str = "worker"
    tick_seconds: float = 1.0
    probe_seconds: float = 5.0
    round_trip_seconds: float = 20.0
    concurrency: int = 4

    @model_validator(mode="after")
    def _coherent(self) -> WorkflowSettings:
        for name in ("service_url", "gateway_url", "engine_url", "provider_url"):
            parts = urlsplit(getattr(self, name))
            if (
                parts.scheme != "http"
                or parts.hostname not in PEERS
                or parts.username
                or parts.path not in ("", "/")
                or parts.query
            ):
                raise SettingsError(f"DATAMATIC_WF_{name.upper()} is not an approved peer.")
        if self.env == "production":
            raise SettingsError("The simulated provider is never used in production.")
        if not 0 <= self.metrics_port <= 65535:
            raise SettingsError("DATAMATIC_WF_METRICS_PORT is out of range.")
        if not 1 <= self.db_pool_size <= 10 or not 1 <= self.concurrency <= 16:
            raise SettingsError("The workflow pool and concurrency must stay small.")
        if not 0.5 <= self.effect_timeout_seconds < self.engine_timeout_seconds <= 60:
            raise SettingsError("The effect must time out before the workflow does.")
        if not (0.1 <= self.tick_seconds <= 60 and 1 <= self.probe_seconds <= 300):
            raise SettingsError("The worker's intervals are out of range.")
        if not self.probe_seconds <= self.round_trip_seconds <= 3600:
            raise SettingsError("The round trip runs no more often than the probe.")
        return self


def load_settings() -> WorkflowSettings:
    return WorkflowSettings()
