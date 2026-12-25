"""DM-04 identity checks that need no database and no issuer.

ID tokens here are signed locally with a throwaway key: these are *synthetic* claim
checks. Real MFA against a local Keycloak runs in the identity journey, and the
database-backed session, RLS and audit tests run in the test container.
"""

from __future__ import annotations

import socket
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from joserfc import jwt
from joserfc.jwk import KeySet, OctKey, RSAKey

from app.datamatic.factory import create_app, expected_routes, route_table
from app.datamatic.identity.oidc import OidcClient, OidcConfig, SignInError
from app.datamatic.identity.routes import IDENTITY_ROUTES
from app.datamatic.identity.sessions import (
    ClaimedSignIn,
    PendingSignIn,
    SessionContext,
    SessionStore,
    new_token,
    safe_return_path,
)
from app.datamatic.settings import RuntimeSettings

ISSUER = "https://issuer.test/realms/datamatic"
CLIENT = "datamatic-web"
NONCE = "n-0123456789"
SECRET_MARKER = "synthetic-client-secret-marker-41c2"  # noqa: S105 - synthetic
CODE_MARKER = "synthetic-authorization-code-marker-77"


def config(**extra: Any) -> OidcConfig:
    values: dict[str, Any] = {
        "issuer": ISSUER,
        "client_id": CLIENT,
        "client_secret": SECRET_MARKER,
        "authorization_endpoint": f"{ISSUER}/protocol/openid-connect/auth",
        "token_endpoint": f"{ISSUER}/protocol/openid-connect/token",
        "jwks_uri": f"{ISSUER}/protocol/openid-connect/certs",
        "redirect_uri": "https://web.test/api/auth/callback",
        "mfa_acr": "mfa",
        "max_auth_age_seconds": 600,
        "ca_file": None,
    }
    values.update(extra)
    return OidcConfig(**values)


KEY = RSAKey.generate_key(2048, parameters={"kid": "k1", "use": "sig"})
OTHER_KEY = RSAKey.generate_key(2048, parameters={"kid": "k1", "use": "sig"})


def client_with_keys(*keys: RSAKey) -> OidcClient:
    oidc = OidcClient(config())
    oidc._keys = KeySet([*keys])  # noqa: SLF001 - preload: no network in this test
    oidc._keys_fetched_at = time.monotonic()  # noqa: SLF001
    return oidc


def claims(**override: Any) -> dict[str, Any]:
    now = int(time.time())
    base: dict[str, Any] = {
        "iss": ISSUER,
        "aud": CLIENT,
        "azp": CLIENT,
        "sub": str(uuid.uuid4()),
        "exp": now + 300,
        "iat": now,
        "auth_time": now - 5,
        "nonce": NONCE,
        "acr": "mfa",
    }
    base.update(override)
    return {k: v for k, v in base.items() if v is not None}


def sign(payload: dict[str, Any], key: Any = KEY, alg: str = "RS256") -> str:
    return jwt.encode({"alg": alg, "kid": "k1"}, payload, key)


async def verify(token: str, oidc: OidcClient | None = None, nonce: str = NONCE) -> Any:
    return await (oidc or client_with_keys(KEY)).verify_id_token(token, nonce=nonce)


async def test_a_valid_mfa_token_yields_the_issuer_and_subject() -> None:
    payload = claims()
    identity = await verify(sign(payload))
    assert (identity.issuer, identity.subject, identity.acr) == (ISSUER, payload["sub"], "mfa")
    assert identity.auth_time.tzinfo is UTC


@pytest.mark.parametrize(
    "override, code",
    [
        ({"iss": "https://other.test/realms/datamatic"}, "token_invalid"),
        ({"aud": "another-client"}, "token_invalid"),
        ({"aud": [CLIENT, "another-client"], "azp": "another-client"}, "token_invalid"),
        ({"exp": int(time.time()) - 120}, "token_invalid"),
        ({"nonce": "replayed-nonce"}, "token_invalid"),
        ({"nonce": None}, "token_invalid"),
        ({"sub": None}, "token_invalid"),
        ({"acr": None}, "mfa_required"),
        ({"acr": "pwd"}, "mfa_required"),
        ({"acr": "1"}, "mfa_required"),
        ({"auth_time": None}, "mfa_required"),
        ({"auth_time": int(time.time()) - 3600}, "mfa_required"),
        ({"auth_time": int(time.time()) + 600}, "mfa_required"),
    ],
    ids=[
        "issuer",
        "audience",
        "azp",
        "expired",
        "nonce",
        "no-nonce",
        "no-subject",
        "no-acr",
        "password-only-acr",
        "numeric-acr",
        "no-auth-time",
        "stale-auth",
        "future-auth",
    ],
)
async def test_claims_are_refused(override: dict[str, Any], code: str) -> None:
    with pytest.raises(SignInError) as refused:
        await verify(sign(claims(**override)))
    assert refused.value.code == code


async def test_signatures_must_come_from_the_issuers_published_keys() -> None:
    # A token signed by another key with the same kid: the refreshed set is not yet due,
    # so the cached keys are used again and the token is refused.
    with pytest.raises(SignInError) as refused:
        await verify(sign(claims(), OTHER_KEY))
    assert refused.value.code == "token_invalid"


async def test_symmetric_and_unsigned_tokens_are_refused() -> None:
    hmac_key = OctKey.import_key(SECRET_MARKER)
    with pytest.raises(SignInError):
        await verify(jwt.encode({"alg": "HS256"}, claims(), hmac_key))
    header = "eyJhbGciOiJub25lIn0"  # {"alg":"none"}
    body = sign(claims()).split(".")[1]
    with pytest.raises(SignInError):
        await verify(f"{header}.{body}.")
    with pytest.raises(SignInError):
        await verify("not-a-token")


def test_the_authorization_request_uses_pkce_s256_and_asks_for_mfa() -> None:
    url = OidcClient(config()).authorization_url(
        state="s" * 43, nonce=NONCE, code_verifier="v" * 64
    )
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == config().authorization_endpoint
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT
    assert query["redirect_uri"] == "https://web.test/api/auth/callback"
    assert query["code_challenge_method"] == "S256"
    assert len(query["code_challenge"]) == 43 and query["code_challenge"] != "v" * 64
    assert query["state"] == "s" * 43 and query["nonce"] == NONCE
    assert query["acr_values"] == "mfa" and query["prompt"] == "login"
    assert "openid" in query["scope"].split()
    assert SECRET_MARKER not in url and "v" * 64 not in url


@pytest.mark.parametrize(
    "candidate, expected",
    [
        ("/today", "/today"),
        ("/today?outlet=jurong-east", "/today?outlet=jurong-east"),
        (
            "/today?outlet=tampines&evidence=metric:net_sales",
            "/today?outlet=tampines&evidence=metric:net_sales",
        ),
        ("/connections/workflow-health", "/connections/workflow-health"),
        (
            "/connections/workflow-health?show=waiting&job=0b6f3a52-6f1c-4d0e-9a35-1f0f3a1c2d4e",
            "/connections/workflow-health?show=waiting&job=0b6f3a52-6f1c-4d0e-9a35-1f0f3a1c2d4e",
        ),
        ("/connections/workflow-health?show=waiting&job=1", "/today"),
        ("/connections/workflow-health?next=//evil.test", "/today"),
        ("https://evil.test/today", "/today"),
        ("//evil.test/today", "/today"),
        ("/today/../admin", "/today"),
        ("/today?next=https://evil.test", "/today"),
        ("/\\evil.test", "/today"),
        ("/today\r\nSet-Cookie: x=y", "/today"),
        ("/preview/today", "/today"),
        (None, "/today"),
    ],
)
def test_return_destinations_are_restricted_to_approved_local_paths(
    candidate: str | None, expected: str
) -> None:
    assert safe_return_path(candidate) == expected


def test_tokens_are_opaque_and_csrf_is_bound_to_the_session() -> None:
    token = new_token()
    assert len(token) == 43 and token != new_token()
    store = SessionStore(None, RuntimeSettings(_env_file=None), b"k" * 32)  # type: ignore[arg-type, call-arg]
    one = _ctx()
    two = _ctx()
    assert store.csrf_ok(one, store.csrf_token(one))
    assert not store.csrf_ok(one, store.csrf_token(two))
    assert not store.csrf_ok(one, None) and not store.csrf_ok(one, "")
    other_key = SessionStore(None, RuntimeSettings(_env_file=None), b"j" * 32)  # type: ignore[arg-type, call-arg]
    assert not other_key.csrf_ok(one, store.csrf_token(one))


def _ctx() -> SessionContext:
    now = datetime.now(UTC)
    return SessionContext(
        uuid.uuid4(), uuid.uuid4(), "00" * 32, "Synthetic", "Manager", 1, now, now
    )


# ── settings ───────────────────────────────────────────────────────────────────


def identity_settings(tmp_path: Path, port: int = 1, **extra: Any) -> RuntimeSettings:
    for name, value in (
        ("runtime_password", "synthetic-password-marker-7d1f"),
        ("client_secret", SECRET_MARKER),
        ("identity_key", "synthetic-identity-key-marker-" + "x" * 16),
    ):
        (tmp_path / name).write_text(value, encoding="utf-8")
    values: dict[str, Any] = {
        "mode": "data",
        "db_host": "127.0.0.1",
        "db_port": port,
        "db_user": "datamatic_runtime",
        "db_password_file": str(tmp_path / "runtime_password"),
        "identity": "oidc",
        "oidc_issuer": ISSUER,
        "oidc_client_id": CLIENT,
        "oidc_client_secret_file": str(tmp_path / "client_secret"),
        "oidc_authorization_endpoint": config().authorization_endpoint,
        "oidc_token_endpoint": config().token_endpoint,
        "oidc_jwks_uri": config().jwks_uri,
        "oidc_redirect_uri": "https://web.test/api/auth/callback",
        "identity_key_file": str(tmp_path / "identity_key"),
    }
    values.update(extra)
    return RuntimeSettings(_env_file=None, **values)  # type: ignore[arg-type]


def test_identity_is_off_by_default_and_needs_data_mode(tmp_path: Path) -> None:
    assert not RuntimeSettings(_env_file=None).identity_enabled  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="data mode"):
        RuntimeSettings(_env_file=None, identity="oidc")  # type: ignore[call-arg]
    assert identity_settings(tmp_path).identity_enabled


@pytest.mark.parametrize(
    "extra, message",
    [
        ({"oidc_issuer": ""}, "DATAMATIC_OIDC_ISSUER"),
        ({"oidc_token_endpoint": "http://issuer.test/token"}, "https"),
        ({"oidc_redirect_uri": "http://web.test/cb"}, "https"),
        ({"session_idle_seconds": 10}, "Session expiry"),
        ({"session_idle_seconds": 7200, "session_absolute_seconds": 3600}, "Session expiry"),
        ({"session_grace_seconds": 600}, "GRACE"),
        ({"oidc_max_auth_age_seconds": 86400}, "AUTH_AGE"),
    ],
)
def test_unusable_identity_settings_fail_closed(
    tmp_path: Path, extra: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        identity_settings(tmp_path, **extra)


def test_a_short_identity_key_stops_startup(tmp_path: Path) -> None:
    settings = identity_settings(tmp_path)
    Path(settings.identity_key_file).write_text("short", encoding="utf-8")
    with pytest.raises(RuntimeError, match="too short"):
        create_app(settings)


# ── the signed-in API without a database: routes, headers, refusals ─────────────


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def app(tmp_path: Path) -> FastAPI:
    return create_app(identity_settings(tmp_path, closed_port()))


def client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://datamatic.test")


def test_the_route_table_is_exactly_the_identity_allowlist(app: FastAPI) -> None:
    assert route_table(app) == expected_routes(_settings())
    assert IDENTITY_ROUTES <= route_table(app)
    assert not any("preview" in path for _, path in route_table(app))


def _settings() -> RuntimeSettings:
    return RuntimeSettings(  # type: ignore[call-arg]
        _env_file=None,
        mode="data",
        db_host="h",
        db_user="datamatic_runtime",
        db_password_file="unused",  # noqa: S106 - never read
        identity="oidc",
        oidc_issuer=ISSUER,
        oidc_client_id=CLIENT,
        oidc_client_secret_file="unused",  # noqa: S106 - never read
        oidc_authorization_endpoint=config().authorization_endpoint,
        oidc_token_endpoint=config().token_endpoint,
        oidc_jwks_uri=config().jwks_uri,
        oidc_redirect_uri="https://web.test/api/auth/callback",
        identity_key_file="unused",
    )


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/api/v1/me"),
        ("GET", "/api/v1/outlets"),
        ("GET", "/api/v1/today?outlet_id=tampines"),
        ("GET", "/api/v1/admin/employees/00000000-0000-0000-0000-000000000000/grants"),
    ],
)
async def test_without_a_session_nothing_is_served_and_nothing_is_cached(
    app: FastAPI, method: str, path: str
) -> None:
    async with client(app) as c:
        response = await c.request(method, path, headers={"Authorization": "Bearer forged"})
    assert response.status_code == 401
    assert response.json()["code"] == "no_session"
    assert response.headers["cache-control"] == "no-store, private"


async def test_a_magic_header_or_role_never_signs_anyone_in(app: FastAPI) -> None:
    forged = {
        "X-Datamatic-Session": "not-a-token",
        "X-Datamatic-Role": "admin",
        "X-Datamatic-Employee": str(uuid.uuid4()),
        "X-Forwarded-User": "manager",
    }
    async with client(app) as c:
        response = await c.get("/api/v1/me", headers=forged)
    # A malformed token never reaches the database: the session has simply ended.
    assert response.status_code == 401 and response.json()["code"] == "session_ended"


async def test_with_the_database_down_errors_are_safe_and_liveness_stays_up(
    app: FastAPI,
) -> None:
    token = new_token()
    async with client(app) as c:
        me = await c.get("/api/v1/me", headers={"X-Datamatic-Session": token})
        start = await c.post("/api/v1/auth/sign-in", json={})
        live = await c.get("/health/live")
    assert me.status_code == 503 and me.json()["code"] == "unavailable"
    assert start.status_code == 503
    assert live.status_code == 200
    for response in (me, start):
        assert token not in response.text and "127.0.0.1" not in response.text


async def test_validation_errors_are_private_too(app: FastAPI) -> None:
    async with client(app) as c:
        response = await c.get("/api/v1/today?outlet_id=../../etc")
    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store, private"


class FakeSessions:
    def __init__(self, store: SessionStore) -> None:
        self.real = store
        self.pending = PendingSignIn(new_token(), new_token(), new_token(), "v" * 64)
        self.claimed: ClaimedSignIn | None = ClaimedSignIn(NONCE, "v" * 64, "/today")

    async def begin_sign_in(self, return_path: str | None) -> tuple[PendingSignIn, str]:
        return self.pending, safe_return_path(return_path)

    async def claim_sign_in(self, binding: str, state: str) -> ClaimedSignIn | None:
        claimed, self.claimed = self.claimed, None  # one-time
        return claimed if state == self.pending.state else None


class RefusingOidc:
    def __init__(self, real: OidcClient, code: str) -> None:
        self.real, self.code = real, code

    def authorization_url(self, **kwargs: str) -> str:
        return self.real.authorization_url(**kwargs)

    async def exchange(self, **_: str) -> Any:
        raise SignInError(self.code)


async def test_sign_in_returns_an_authorization_url_and_never_the_verifier(app: FastAPI) -> None:
    sessions = FakeSessions(app.state.identity.sessions)
    app.state.identity.sessions = sessions
    async with client(app) as c:
        response = await c.post("/api/v1/auth/sign-in", json={"return_path": "https://evil.test/x"})
    body = response.json()
    assert response.status_code == 200
    assert body["return_path"] == "/today"
    assert body["binding"] == sessions.pending.binding
    assert sessions.pending.code_verifier not in response.text
    assert "code_challenge_method=S256" in body["authorization_url"]
    assert SECRET_MARKER not in response.text


@pytest.mark.parametrize(
    "code, status, public",
    [
        ("mfa_required", 401, "mfa_required"),
        ("token_invalid", 400, "callback_invalid"),
        ("exchange_failed", 400, "callback_invalid"),
        ("issuer_unavailable", 503, "issuer_unavailable"),
    ],
)
async def test_callback_refusals_are_typed_and_carry_no_detail(
    app: FastAPI, code: str, status: int, public: str
) -> None:
    sessions = FakeSessions(app.state.identity.sessions)
    app.state.identity.sessions = sessions
    app.state.identity.oidc = RefusingOidc(app.state.identity.oidc, code)
    payload = {
        "binding": sessions.pending.binding,
        "state": sessions.pending.state,
        "code": CODE_MARKER,
    }
    async with client(app) as c:
        first = await c.post("/api/v1/auth/callback", json=payload)
        replay = await c.post("/api/v1/auth/callback", json=payload)
    assert (first.status_code, first.json()["code"]) == (status, public)
    # The transaction was consumed: a replay of the same callback is refused.
    assert (replay.status_code, replay.json()["code"]) == (400, "callback_invalid")
    assert CODE_MARKER not in first.text and CODE_MARKER not in replay.text


async def test_a_callback_with_the_wrong_state_or_an_issuer_error_is_refused(app: FastAPI) -> None:
    sessions = FakeSessions(app.state.identity.sessions)
    app.state.identity.sessions = sessions
    async with client(app) as c:
        wrong = await c.post(
            "/api/v1/auth/callback",
            json={"binding": sessions.pending.binding, "state": new_token(), "code": "c1"},
        )
    assert (wrong.status_code, wrong.json()["code"]) == (400, "callback_invalid")
    sessions.claimed = ClaimedSignIn(NONCE, "v" * 64, "/today")
    async with client(app) as c:
        cancelled = await c.post(
            "/api/v1/auth/callback",
            json={
                "binding": sessions.pending.binding,
                "state": sessions.pending.state,
                "error": "access_denied",
            },
        )
    assert (cancelled.status_code, cancelled.json()["code"]) == (401, "sign_in_cancelled")


async def test_sign_out_without_a_session_is_already_done(app: FastAPI) -> None:
    async with client(app) as c:
        response = await c.post("/api/v1/auth/sign-out")
    assert response.status_code == 200 and response.json() == {"status": "signed_out"}
