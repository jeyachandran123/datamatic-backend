"""Signed service envelopes, private version 1 (JOSE, ES256, through joserfc).

An envelope is a compact JWS whose claims are the whole message: who signed it, which service
it is for, what it may be used for, when it was issued and stops being valid, a unique
delivery ID, the account and connection revision it was built against, and a small typed body.
The signature covers all of it, so the workflow engine can carry an envelope but never change
or reuse it elsewhere.

``open_envelope`` refuses, before anything else looks at a message, whatever is oversized,
malformed, unsupported, wrongly signed, for another recipient or purpose, not yet valid,
expired or valid for too long. Refusals are fixed codes; no part of the message is repeated.

Each direction has its own key pair and issuer name. A verifier holds public keys only.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal, TypeVar

from joserfc import jws, jwt
from joserfc.errors import JoseError
from joserfc.jwk import ECKey
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError

VERSION = 1
TYPE = "dm-envelope+jwt"
ALGORITHM = "ES256"
#: Refused by length before any parsing. Only the two purposes that carry free text, which
#: never pass through the engine, may be larger.
MAX_ENVELOPE_BYTES = 8192
MAX_CONTENT_ENVELOPE_BYTES = 40960
#: The longest validity any envelope may claim, and the tolerated clock difference.
MAX_LIFETIME_SECONDS = 120
CLOCK_SKEW_SECONDS = 5

SERVICE = "dm.workflow.service"
GATEWAY = "dm.workflow.gateway"

INTAKE = "dm.gateway.intake"
RECEIPTS = "dm.gateway.receipts"
DISPATCH = "dm.worker.dispatch"
PROVIDER = "provider.simulated"

Account = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")]
External = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$")]
OrderRef = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2,4}-[A-Z0-9-]{1,24}$")]
ContentRef = Annotated[str, StringConstraints(pattern=r"^cr_[0-9a-f]{40}$")]
OperationKey = Annotated[str, StringConstraints(pattern=r"^op_[0-9a-f]{40}$")]
RouteKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
#: The one simulated provider. A real provider arrives with its adapter in DM-05B.
Provider = Literal["whatsapp"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SupplierFields(Strict):
    """Bounded facts about the order. Free text never belongs here."""

    status: Literal["confirmed", "delayed", "partial", "cancelled"]
    expected_on: Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None = None
    #: The provider's own route key, for an account that serves several outlets.
    route: RouteKey | None = None


class EventBody(Strict):
    kind: Literal["supplier_update"]
    external_id: External
    revision: Annotated[int, Field(ge=1, le=100000)]
    order_ref: OrderRef
    sender_ref: External
    fields: SupplierFields
    content_ref: ContentRef | None = None
    occurred_at: AwareDatetime


class ContentBody(Strict):
    external_id: External
    text: Annotated[str, StringConstraints(min_length=1, max_length=4000)]


class AccountBody(Strict):
    pass


class DispatchBody(Strict):
    job_id: uuid.UUID
    attempt: Annotated[int, Field(ge=1, le=10000)]
    payload_sha256: Sha256


class ReceiptBody(Strict):
    receipt_id: External
    operation_key: OperationKey
    attempt: Annotated[int, Field(ge=1, le=10000)]
    kind: Literal["accepted", "delivered", "failed"]
    occurred_at: AwareDatetime


class ReconcileBody(Strict):
    job_id: uuid.UUID
    attempt: Annotated[int, Field(ge=1, le=10000)]


class ProbeBody(Strict):
    nonce: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]


class ProviderUpdate(Strict):
    """What the simulated provider sends to the gateway: the message and its free text."""

    kind: Literal["supplier_update"]
    external_id: External
    revision: Annotated[int, Field(ge=1, le=100000)]
    order_ref: OrderRef
    sender_ref: External
    fields: SupplierFields
    text: Annotated[str, StringConstraints(min_length=1, max_length=4000)] | None = None
    occurred_at: AwareDatetime


@dataclass(frozen=True)
class Purpose:
    """Who may sign it, who receives it and the body it carries."""

    issuer: str
    audience: str
    body: type[Strict]
    max_bytes: int = MAX_ENVELOPE_BYTES


PURPOSES: Mapping[str, Purpose] = {
    "provider.update": Purpose(PROVIDER, GATEWAY, ProviderUpdate, MAX_CONTENT_ENVELOPE_BYTES),
    "provider.receipt": Purpose(PROVIDER, GATEWAY, ReceiptBody),
    "account.resolve": Purpose(INTAKE, SERVICE, AccountBody),
    "content.stage": Purpose(INTAKE, SERVICE, ContentBody, MAX_CONTENT_ENVELOPE_BYTES),
    "event.intake": Purpose(INTAKE, SERVICE, EventBody),
    "receipt.record": Purpose(RECEIPTS, SERVICE, ReceiptBody),
    "job.dispatch": Purpose(DISPATCH, SERVICE, DispatchBody),
    "job.reconcile": Purpose(DISPATCH, SERVICE, ReconcileBody),
    "engine.probe": Purpose(DISPATCH, SERVICE, ProbeBody),
}


class Claims(BaseModel):
    """Exactly these claims; anything missing, extra or of another type is malformed."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    v: int
    iss: str
    aud: str
    purpose: str
    iat: int
    exp: int
    jti: str
    provider: str | None = None
    account: str | None = None
    connection_revision: int | None = None
    body: dict[str, Any]


class EnvelopeRefused(Exception):
    """Refused before any business processing. ``code`` is fixed vocabulary."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Envelope:
    """A verified envelope."""

    purpose: str
    issuer: str
    delivery_id: uuid.UUID
    expires_at: int
    provider: str
    account: str
    connection_revision: int | None
    body: Strict


B = TypeVar("B", bound=Strict)


def body_of(envelope: Envelope, kind: type[B]) -> B:
    if not isinstance(envelope.body, kind):  # pragma: no cover - purpose fixes the type
        raise EnvelopeRefused("malformed")
    return envelope.body


def new_key(key_id: str) -> ECKey:
    """A fresh P-256 pair for one direction of one run."""
    return ECKey.generate_key("P-256", {"kid": key_id, "use": "sig", "alg": ALGORITHM})


def load_key(pem: str, issuer: str) -> ECKey:
    return ECKey.import_key(pem, {"kid": issuer, "use": "sig", "alg": ALGORITHM})


class Signer:
    """Signs for one issuer with its private key."""

    def __init__(self, issuer: str, key: ECKey, clock: Callable[[], float] = time.time) -> None:
        self.issuer = issuer
        self._key = key
        self._clock = clock

    def sign(
        self,
        purpose: str,
        body: Strict,
        *,
        provider: str,
        account: str,
        connection_revision: int | None = None,
        lifetime: int = 60,
        delivery_id: uuid.UUID | None = None,
    ) -> str:
        rule = PURPOSES[purpose]
        if rule.issuer != self.issuer or not isinstance(body, rule.body):
            raise ValueError("This identity may not sign that purpose.")
        now = int(self._clock())
        claims = {
            "v": VERSION,
            "iss": self.issuer,
            "aud": rule.audience,
            "purpose": purpose,
            "iat": now,
            "exp": now + min(lifetime, MAX_LIFETIME_SECONDS),
            "jti": str(delivery_id or uuid.uuid4()),
            "provider": provider,
            "account": account,
            "connection_revision": connection_revision,
            "body": body.model_dump(mode="json"),
        }
        header = {"alg": ALGORITHM, "typ": TYPE, "kid": self.issuer}
        return jwt.encode(header, claims, self._key, algorithms=[ALGORITHM])


class Verifier:
    """Accepts envelopes addressed to one recipient, from issuers whose public key it holds."""

    def __init__(
        self, audience: str, keys: Mapping[str, ECKey], clock: Callable[[], float] = time.time
    ) -> None:
        self.audience = audience
        self._keys = dict(keys)
        self._clock = clock

    def open(self, token: str, *purposes: str) -> Envelope:
        """The verified envelope, or :class:`EnvelopeRefused`."""
        limit = max(PURPOSES[p].max_bytes for p in purposes)
        if len(token) > limit:
            raise EnvelopeRefused("oversized")
        # The header is read to choose a key and is trusted for nothing else.
        try:
            header = jws.extract_compact(token.encode("ascii")).headers()
        except (JoseError, ValueError, UnicodeError):
            raise EnvelopeRefused("malformed") from None
        if header.get("alg") != ALGORITHM or header.get("typ") != TYPE or "crit" in header:
            raise EnvelopeRefused("unsupported")
        key = self._keys.get(str(header.get("kid")))
        if key is None:
            raise EnvelopeRefused("unknown_issuer")
        try:
            raw = jwt.decode(token, key, algorithms=[ALGORITHM]).claims
        except (JoseError, ValueError):
            raise EnvelopeRefused("invalid_signature") from None
        if raw.get("v") != VERSION:
            raise EnvelopeRefused("unsupported")
        try:
            claims = Claims.model_validate(raw)
            delivery = uuid.UUID(claims.jti)
        except (ValidationError, ValueError):
            raise EnvelopeRefused("malformed") from None
        rule = PURPOSES.get(claims.purpose)
        if rule is None:
            raise EnvelopeRefused("unsupported")
        if claims.iss != header["kid"] or claims.iss != rule.issuer:
            raise EnvelopeRefused("unknown_issuer")
        if claims.aud != self.audience or rule.audience != self.audience:
            raise EnvelopeRefused("wrong_audience")
        if claims.purpose not in purposes:
            raise EnvelopeRefused("wrong_purpose")
        now = self._clock()
        if claims.exp - claims.iat > MAX_LIFETIME_SECONDS or claims.exp <= claims.iat:
            raise EnvelopeRefused("malformed")
        if claims.iat > now + CLOCK_SKEW_SECONDS:
            raise EnvelopeRefused("not_yet_valid")
        if claims.exp <= now - CLOCK_SKEW_SECONDS:
            raise EnvelopeRefused("expired")
        if claims.provider is None or claims.account is None:
            raise EnvelopeRefused("malformed")
        try:
            _Subject.model_validate({"provider": claims.provider, "account": claims.account})
            body = rule.body.model_validate(claims.body)
        except ValidationError:
            raise EnvelopeRefused("malformed") from None
        return Envelope(
            purpose=claims.purpose,
            issuer=claims.iss,
            delivery_id=delivery,
            expires_at=claims.exp,
            provider=claims.provider,
            account=claims.account,
            connection_revision=claims.connection_revision,
            body=body,
        )


class _Subject(Strict):
    provider: Provider
    account: Account
