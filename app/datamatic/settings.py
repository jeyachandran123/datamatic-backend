"""Settings for the supported Datamatic runtime.

Only ``DATAMATIC_``-prefixed names are read, from the process or from the
``.env.datamatic`` file, so a generic ``APP_ENV``, ``LOG_LEVEL`` or ``DB_HOST``
left on a machine by another product can never change this process. A
process variable outranks the file; the file outranks the defaults.

``DATAMATIC_SETTINGS_FILE`` names a different file explicitly. No other dotenv
file is ever opened.

Two modes (DM-02):

``standalone`` (default)
    No database, no readiness route, no metrics listener unless one is named:
    the process makes no infrastructure connection at all.
``data``
    PostgreSQL through the *runtime* role only. ``/health/ready`` is served, a
    bounded readiness probe runs in the background, and migrations are never
    run by the API: they are an explicit, separate step (``python -m
    app.datamatic.db``). The password is read from a file, never from a
    variable, so it does not appear in the process environment.
"""

from __future__ import annotations

import os
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: The only dotenv file read unless DATAMATIC_SETTINGS_FILE names another.
ENV_FILE = ".env.datamatic"
SETTINGS_FILE_VARIABLE = "DATAMATIC_SETTINGS_FILE"

#: Roles the API must never log in as: bootstrap (superuser) and migration owner.
PRIVILEGED_ROLES = frozenset({"postgres", "dm_bootstrap", "datamatic_migrator"})


class SettingsError(ValueError):
    """Unusable configuration. The message never contains a configured value."""


class RuntimeSettings(BaseSettings):
    """What the process needs to know. Nothing selects a service unless ``mode`` is ``data``."""

    model_config = SettingsConfigDict(
        env_prefix="DATAMATIC_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,
    )

    env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    #: Comma-separated optional modules to enable. Empty: none.
    modules: str = ""

    #: ``standalone`` connects to nothing; ``data`` uses PostgreSQL (runtime role only).
    mode: Literal["standalone", "data"] = "standalone"
    db_host: str = ""
    db_port: int = 5432
    db_name: str = "datamatic"
    db_user: str = ""
    #: File holding the runtime role's password (for example a container secret).
    db_password_file: str = ""
    #: Connections the runtime pool may hold. Small on purpose: readiness shares it.
    db_pool_size: int = 2
    #: Seconds between background readiness probes in data mode.
    readiness_interval_seconds: float = 5.0

    #: Private metrics listener. Port 0 (default): no listener at all.
    metrics_host: str = "127.0.0.1"
    metrics_port: int = 0
    #: Local OpenTelemetry spans (no exporter, no collector) for log correlation.
    tracing: bool = False

    # ── DM-04: company sign-in (OpenID Connect) and sessions. Data mode only. ──
    #: ``off`` (default): no sign-in routes at all. ``oidc``: company sign-in.
    identity: Literal["off", "oidc"] = "off"
    #: Exact issuer identifier; the ID token's ``iss`` must equal it.
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    #: File holding the client secret (never the secret itself).
    oidc_client_secret_file: str = ""
    #: Where the browser is sent to sign in (the issuer's public address).
    oidc_authorization_endpoint: str = ""
    #: Server-side endpoints, which may use the issuer's private address.
    oidc_token_endpoint: str = ""
    oidc_jwks_uri: str = ""
    #: CA bundle that verifies the issuer's TLS certificate (empty: the system store).
    oidc_ca_file: str = ""
    #: The one callback address registered with the issuer, compared exactly.
    oidc_redirect_uri: str = ""
    #: ``acr`` values this issuer uses for a second factor. Anything else is refused.
    oidc_mfa_acr: str = "mfa"
    #: The longest accepted gap between the issuer's ``auth_time`` and the callback.
    oidc_max_auth_age_seconds: int = 600
    #: Sessions: idle and absolute expiry, rotation interval, rotation grace.
    session_idle_seconds: int = 1800
    session_absolute_seconds: int = 43200
    session_rotate_seconds: int = 900
    session_grace_seconds: int = 30
    #: File holding the key for keyed hashes: CSRF tokens and phone numbers (never stored raw).
    identity_key_file: str = ""
    #: DM-05: where connection credential references resolve. ``none``: nowhere (every
    #: local check reports the store unavailable). ``test``: the isolated test adapter,
    #: which resolves synthetic references only and is refused in production.
    credential_store: Literal["none", "test"] = "none"

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _coherent(self) -> RuntimeSettings:
        if not 0 <= self.metrics_port <= 65535:
            raise SettingsError("DATAMATIC_METRICS_PORT is out of range.")
        if not 1 <= self.db_pool_size <= 10:
            raise SettingsError("DATAMATIC_DB_POOL_SIZE must be between 1 and 10.")
        if not 1.0 <= self.readiness_interval_seconds <= 300.0:
            raise SettingsError("DATAMATIC_READINESS_INTERVAL_SECONDS must be 1 to 300.")
        if self.identity == "oidc":
            self._check_identity()
        if self.credential_store == "test" and self.env == "production":
            raise SettingsError("The test credential store is never used in production.")
        if self.mode != "data":
            return self
        missing = [
            name
            for name, value in (
                ("DATAMATIC_DB_HOST", self.db_host),
                ("DATAMATIC_DB_USER", self.db_user),
                ("DATAMATIC_DB_PASSWORD_FILE", self.db_password_file),
            )
            if not value.strip()
        ]
        if missing:
            raise SettingsError(f"Data mode needs {', '.join(missing)}.")
        if self.db_user.strip().lower() in PRIVILEGED_ROLES:
            raise SettingsError(
                "Data mode runs with the runtime role only, never a privileged one."
            )
        if not self.db_name.startswith("datamatic"):
            raise SettingsError("DATAMATIC_DB_NAME must name a Datamatic database.")
        if not 1 <= self.db_port <= 65535:
            raise SettingsError("DATAMATIC_DB_PORT is out of range.")
        return self

    def _check_identity(self) -> None:
        if self.mode != "data":
            raise SettingsError("Company sign-in needs data mode (sessions live in PostgreSQL).")
        required = {
            "DATAMATIC_OIDC_ISSUER": self.oidc_issuer,
            "DATAMATIC_OIDC_CLIENT_ID": self.oidc_client_id,
            "DATAMATIC_OIDC_CLIENT_SECRET_FILE": self.oidc_client_secret_file,
            "DATAMATIC_OIDC_AUTHORIZATION_ENDPOINT": self.oidc_authorization_endpoint,
            "DATAMATIC_OIDC_TOKEN_ENDPOINT": self.oidc_token_endpoint,
            "DATAMATIC_OIDC_JWKS_URI": self.oidc_jwks_uri,
            "DATAMATIC_OIDC_REDIRECT_URI": self.oidc_redirect_uri,
            "DATAMATIC_OIDC_MFA_ACR": self.oidc_mfa_acr,
            "DATAMATIC_IDENTITY_KEY_FILE": self.identity_key_file,
        }
        missing = [name for name, value in required.items() if not value.strip()]
        if missing:
            raise SettingsError(f"Company sign-in needs {', '.join(missing)}.")
        for name in (
            "DATAMATIC_OIDC_ISSUER",
            "DATAMATIC_OIDC_AUTHORIZATION_ENDPOINT",
            "DATAMATIC_OIDC_TOKEN_ENDPOINT",
            "DATAMATIC_OIDC_JWKS_URI",
            "DATAMATIC_OIDC_REDIRECT_URI",
        ):
            if not required[name].startswith("https://"):
                raise SettingsError(f"{name} must be an https address.")
        if not 60 <= self.session_idle_seconds <= self.session_absolute_seconds <= 86400:
            raise SettingsError("Session expiry must satisfy 60 <= idle <= absolute <= 86400.")
        if not 10 <= self.session_rotate_seconds <= self.session_absolute_seconds:
            raise SettingsError("DATAMATIC_SESSION_ROTATE_SECONDS is out of range.")
        if not 0 <= self.session_grace_seconds <= 120:
            raise SettingsError("DATAMATIC_SESSION_GRACE_SECONDS must be 0 to 120.")
        if not 30 <= self.oidc_max_auth_age_seconds <= 3600:
            raise SettingsError("DATAMATIC_OIDC_MAX_AUTH_AGE_SECONDS must be 30 to 3600.")

    @property
    def identity_enabled(self) -> bool:
        return self.identity == "oidc"

    @property
    def module_names(self) -> list[str]:
        return [name.strip().lower() for name in self.modules.split(",") if name.strip()]

    @property
    def data_mode(self) -> bool:
        return self.mode == "data"


def load_settings() -> RuntimeSettings:
    """Read settings from the process and the one selected file."""
    env_file = os.environ.get(SETTINGS_FILE_VARIABLE, "").strip() or ENV_FILE
    return RuntimeSettings(_env_file=env_file)  # type: ignore[call-arg]
