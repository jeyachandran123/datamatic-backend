"""Company sign-in with OpenID Connect: authorization code flow, PKCE S256, server side.

Authlib builds the authorization request (PKCE S256) and exchanges the code; joserfc
validates the ID token. Validation is complete and fails closed:

* signature with the issuer's published keys (asymmetric algorithms only),
* ``iss`` equal to the configured issuer, ``aud`` containing this client (and
  ``azp`` equal to it when there are several audiences), ``exp``, ``iat``,
* the ``nonce`` stored with this one-time transaction,
* MFA assurance: ``acr`` equal to the value this issuer uses for a second factor,
  and a recent ``auth_time`` (the request asks for a fresh sign-in).

Provider tokens never leave this module: the access and refresh tokens are
discarded unread, and the ID token is dropped once validated. Nothing here logs a
token, a code, a state or a nonce.
"""

from __future__ import annotations

import ssl
import time
import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from authlib.deprecate import AuthlibDeprecationWarning
from authlib.oauth2.rfc6749.errors import OAuth2Error
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from app.datamatic.db.engine import read_secret
from app.datamatic.settings import RuntimeSettings

# Authlib 1.10 prefers the httpx2 package and warns once when it falls back to httpx,
# which is the pinned, maintained client this project declares. Only that warning is
# silenced, only for this import.
with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore", message="The httpx module is deprecated", category=AuthlibDeprecationWarning
    )
    from authlib.integrations.httpx_client import AsyncOAuth2Client

#: Only asymmetric signatures from the issuer's published keys.
ALGORITHMS = ["RS256", "PS256", "ES256"]
HTTP_TIMEOUT_SECONDS = 5.0
CLOCK_LEEWAY_SECONDS = 30
#: How often an unknown key ID may trigger a fresh key download.
JWKS_REFRESH_MIN_SECONDS = 30.0


class SignInError(Exception):
    """A refused sign-in. ``code`` is one of a fixed set; there is never any detail."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class OidcConfig:
    issuer: str
    client_id: str
    client_secret: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    redirect_uri: str
    mfa_acr: str
    max_auth_age_seconds: int
    ca_file: str | None

    @classmethod
    def from_settings(cls, settings: RuntimeSettings) -> OidcConfig:
        return cls(
            issuer=settings.oidc_issuer,
            client_id=settings.oidc_client_id,
            client_secret=read_secret(settings.oidc_client_secret_file, "client secret"),
            authorization_endpoint=settings.oidc_authorization_endpoint,
            token_endpoint=settings.oidc_token_endpoint,
            jwks_uri=settings.oidc_jwks_uri,
            redirect_uri=settings.oidc_redirect_uri,
            mfa_acr=settings.oidc_mfa_acr,
            max_auth_age_seconds=settings.oidc_max_auth_age_seconds,
            ca_file=settings.oidc_ca_file or None,
        )

    def tls(self) -> ssl.SSLContext:
        context = ssl.create_default_context(cafile=self.ca_file)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context


@dataclass(frozen=True)
class VerifiedIdentity:
    issuer: str
    subject: str
    acr: str
    auth_time: datetime


class OidcClient:
    def __init__(self, config: OidcConfig) -> None:
        self.config = config
        self._keys: KeySet | None = None
        self._keys_fetched_at = 0.0

    def _client(self, **extra: Any) -> AsyncOAuth2Client:
        return AsyncOAuth2Client(
            client_id=self.config.client_id,
            client_secret=self.config.client_secret,
            token_endpoint_auth_method="client_secret_basic",  # noqa: S106 - a method name
            redirect_uri=self.config.redirect_uri,
            scope="openid",
            code_challenge_method="S256",
            verify=self.config.tls(),
            timeout=HTTP_TIMEOUT_SECONDS,
            trust_env=False,  # never a proxy or certificate setting from the environment
            follow_redirects=False,
            **extra,
        )

    def authorization_url(self, *, state: str, nonce: str, code_verifier: str) -> str:
        client = self._client()
        url, _ = client.create_authorization_url(
            self.config.authorization_endpoint,
            state=state,
            nonce=nonce,
            code_verifier=code_verifier,
            # Ask for the second factor and for a fresh sign-in every time.
            acr_values=self.config.mfa_acr,
            prompt="login",
        )
        return str(url)

    async def exchange(self, *, code: str, code_verifier: str, nonce: str) -> VerifiedIdentity:
        try:
            async with self._client() as client:
                token = await client.fetch_token(
                    self.config.token_endpoint,
                    grant_type="authorization_code",
                    code=code,
                    code_verifier=code_verifier,
                )
        except httpx.TransportError:
            # The issuer could not be reached: an outage, not a bad callback.
            raise SignInError("issuer_unavailable") from None
        except (OAuth2Error, httpx.HTTPError, ValueError):
            raise SignInError("exchange_failed") from None
        id_token = token.get("id_token") if isinstance(token, Mapping) else None
        if not isinstance(id_token, str) or not id_token:
            raise SignInError("exchange_failed")
        return await self.verify_id_token(id_token, nonce=nonce)

    async def _key_set(self, *, refresh: bool = False) -> KeySet:
        now = time.monotonic()
        if self._keys is not None and not refresh:
            return self._keys
        if self._keys is not None and now - self._keys_fetched_at < JWKS_REFRESH_MIN_SECONDS:
            return self._keys
        try:
            async with httpx.AsyncClient(
                verify=self.config.tls(),
                timeout=HTTP_TIMEOUT_SECONDS,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = await client.get(self.config.jwks_uri)
                response.raise_for_status()
                keys = KeySet.import_key_set(response.json())
        except (httpx.HTTPError, ValueError, JoseError):
            raise SignInError("issuer_unavailable") from None
        self._keys, self._keys_fetched_at = keys, now
        return keys

    async def verify_id_token(
        self, id_token: str, *, nonce: str, now: float | None = None
    ) -> VerifiedIdentity:
        try:
            keys = await self._key_set()
            try:
                token = jwt.decode(id_token, keys, algorithms=ALGORITHMS)
            except (JoseError, ValueError):
                keys = await self._key_set(refresh=True)
                token = jwt.decode(id_token, keys, algorithms=ALGORITHMS)
        except SignInError:
            raise
        except (JoseError, ValueError):
            raise SignInError("token_invalid") from None
        return self.check_claims(token.claims, nonce=nonce, now=now)

    def check_claims(
        self, claims: Mapping[str, Any], *, nonce: str, now: float | None = None
    ) -> VerifiedIdentity:
        now = time.time() if now is None else now
        registry = jwt.JWTClaimsRegistry(
            now=int(now),
            leeway=CLOCK_LEEWAY_SECONDS,
            iss={"essential": True, "value": self.config.issuer},
            aud={"essential": True, "value": self.config.client_id},
            sub={"essential": True},
            exp={"essential": True},
            iat={"essential": True},
            nonce={"essential": True, "value": nonce},
        )
        try:
            registry.validate(dict(claims))
        except (JoseError, ValueError, TypeError):
            raise SignInError("token_invalid") from None
        audiences = claims.get("aud")
        if isinstance(audiences, list) and len(audiences) > 1:
            if claims.get("azp") != self.config.client_id:
                raise SignInError("token_invalid")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not 0 < len(subject) <= 255:
            raise SignInError("token_invalid")
        # MFA assurance, as this issuer expresses it. Missing or lower is a refusal.
        acr = claims.get("acr")
        if acr != self.config.mfa_acr:
            raise SignInError("mfa_required")
        auth_time = claims.get("auth_time")
        if not isinstance(auth_time, int | float) or isinstance(auth_time, bool):
            raise SignInError("mfa_required")
        if auth_time > now + CLOCK_LEEWAY_SECONDS or now - auth_time > (
            self.config.max_auth_age_seconds
        ):
            raise SignInError("mfa_required")
        return VerifiedIdentity(
            issuer=self.config.issuer,
            subject=subject,
            acr=acr,
            auth_time=datetime.fromtimestamp(auth_time, UTC),
        )
