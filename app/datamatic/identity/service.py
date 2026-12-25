"""Assemble the signed-in API from settings. Reads secrets now; opens no connection."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.datamatic.db.engine import read_secret
from app.datamatic.identity.oidc import OidcClient, OidcConfig
from app.datamatic.identity.phone import PhoneLinks, SimulatedPhoneSink
from app.datamatic.identity.routes import Identity
from app.datamatic.identity.sessions import SessionStore
from app.datamatic.onboarding.credentials import adapter_for
from app.datamatic.settings import RuntimeSettings

#: The identity key signs CSRF tokens and keys phone hashes. Generated per deployment.
MIN_KEY_LENGTH = 32


def build_identity(settings: RuntimeSettings, engine: AsyncEngine) -> Identity:
    key = read_secret(settings.identity_key_file, "identity key").encode("utf-8")
    if len(key) < MIN_KEY_LENGTH:
        raise RuntimeError("The identity key is too short.")
    config = OidcConfig.from_settings(settings)
    return Identity(
        engine=engine,
        sessions=SessionStore(engine, settings, key),
        oidc=OidcClient(config),
        # DM-04 has no SMS or WhatsApp delivery: codes go to a local simulator only.
        phone=PhoneLinks(engine, key, SimulatedPhoneSink()),
        issuer=config.issuer,
        # DM-05: the isolated test adapter only when explicitly configured (never production).
        credentials=adapter_for(settings.credential_store, engine),
    )


class PrivateResponses:
    """Every API response is private to one employee: never stored by a shared cache.

    Applied to ``/api/`` paths, including errors raised before a route runs (validation,
    404, 405), which the routes' own headers would not cover.
    """

    HEADERS = (
        (b"cache-control", b"no-store, private"),
        (b"pragma", b"no-cache"),
        (b"vary", b"X-Datamatic-Session"),
    )

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not str(scope.get("path", "")).startswith("/api/"):
            await self.app(scope, receive, send)
            return

        async def private(message: Message) -> None:
            if message["type"] == "http.response.start":
                names = {b"cache-control", b"pragma", b"vary"}
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in names]
                message["headers"] = headers + list(self.HEADERS)
            await send(message)

        await self.app(scope, receive, private)
