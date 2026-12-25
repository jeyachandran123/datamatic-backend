"""Request and response bodies of the signed-in API (production contract 2.1.0).

Only safe identity details leave the API: a display name, a role label, the
employee's effective capabilities, the scopes they are granted over, the outlets
they may open, an opaque access version and the session's expiry. Never a token
from the issuer, an email address, a phone number or another employee's data.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.datamatic.today import models as m

Token = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SignInRequest(Strict):
    return_path: Annotated[str | None, Field(max_length=300)] = None


class SignInStart(Strict):
    """Where to send the browser, and the value the web app binds to it (cookie)."""

    authorization_url: Annotated[str, Field(max_length=4000)]
    binding: Token
    return_path: str


class CallbackRequest(Strict):
    binding: Annotated[str, Field(max_length=100)]
    state: Annotated[str, Field(max_length=100)]
    code: Annotated[str | None, Field(max_length=2000)] = None
    error: Annotated[str | None, Field(max_length=100)] = None


class SessionIssued(Strict):
    """For the web app's server only: it becomes the session cookie and nothing else."""

    session_token: Token
    return_path: str


class SignedOut(Strict):
    status: Literal["signed_out"]


class EmployeeSummary(Strict):
    display_name: str
    role_label: str


class ScopeGrant(Strict):
    capability: str
    scope_kind: str
    scope_key: str
    scope_name: str


class SessionTimes(Strict):
    idle_expires_at: datetime
    absolute_expires_at: datetime


class MeResponse(Strict):
    employee: EmployeeSummary
    capabilities: list[str]
    scopes: list[ScopeGrant]
    outlets: list[m.OutletOption]
    #: Changes whenever this employee's access changes. Opaque: compare, never interpret.
    access_version: int
    csrf_token: str
    session: SessionTimes
    #: DM-05: ``setup`` while a designated first administrator has not yet claimed the
    #: installation (no capabilities, no outlets); ``company`` otherwise.
    session_kind: Literal["company", "setup"] = "company"


class SignedInOutlets(Strict):
    """The outlets this employee may open now. No other outlet is ever named."""

    data_label: m.DataLabel
    viewer: m.Viewer
    outlets: list[m.OutletOption]
    default_outlet_id: m.Identifier | None


class GrantAddition(Strict):
    capability: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+){1,4}$")]
    scope_kind: Literal[
        "company",
        "market",
        "brand",
        "legal_entity",
        "outlet",
        "kitchen",
        "project",
        "business_account",
    ]
    scope_key: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]


class GrantChange(Strict):
    revoke: Annotated[list[str], Field(max_length=20)] = []
    add: Annotated[list[GrantAddition], Field(max_length=20)] = []
    reason: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,60}$")]


class GrantChanged(Strict):
    changed: int
    access_version_changed: Literal[True]


class StatusChange(Strict):
    status: Literal["active", "disabled", "exited"]
    reason: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,60}$")]


class StatusChanged(Strict):
    status: Literal["active", "disabled", "exited"]


class GrantSummary(Strict):
    grant_id: str
    capability: str
    scope_kind: str
    scope_key: str


class EmployeeGrants(Strict):
    grants: list[GrantSummary]
