"""Request and response bodies of the onboarding API (production contract 2.1.0).

Only configuration and metadata leave these endpoints: names, keys, states, revisions and
who decided what. Amounts appear only in the reconciliation preview, for holders of
``mapping.reconcile.view``. Credential references are shown by label, never by value.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import Field

from app.datamatic.identity.models import Strict

Key = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
Reason = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,60}$")]
Name = Annotated[str, Field(min_length=1, max_length=200)]
Uuid = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
]
Cutoff = Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]
Timezone = Annotated[str, Field(pattern=r"^[A-Za-z_]+(/[A-Za-z0-9_+-]+){0,2}$", max_length=64)]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
#: An owner picker's opaque selection: bound to the session, the connection and its scope.
SelectionId = Annotated[str, Field(pattern=r"^os_[0-9a-f]{40}$")]
#: An outlet or project owner picker's selection: bound to the session and that record.
OrgOwnerSelection = Annotated[str, Field(pattern=r"^oo_[0-9a-f]{40}$")]
#: Whether a connection has an accountable owner it can operate under.
OwnerState = Literal["eligible", "missing", "review", "not_required"]
Source = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,40}$")]
Code = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")]
Revision = Annotated[int, Field(ge=0, le=1_000_000)]

NodeKind = Literal["company", "market", "brand", "legal_entity", "outlet", "kitchen", "project"]
CreatableKind = Literal["market", "brand", "legal_entity", "outlet", "kitchen", "project"]
Provider = Literal[
    "whatsapp", "gmail", "outlook", "instagram", "facebook_page", "google_business_profile"
]
ItemState = Literal[
    "saved", "incomplete", "locally_verified", "externally_unverified", "blocked", "not_applicable"
]
StepId = Literal["organisation", "people", "mappings", "connections", "review"]


# ── setup status and the claim ──────────────────────────────────────────────────


class SetupItem(Strict):
    id: str
    label: str
    state: ItemState
    detail: str
    #: The corrective action, in plain words, and where it is.
    action: str | None = None
    step: StepId
    target: str | None = None


class SetupStep(Strict):
    id: StepId
    title: str
    state: Literal["complete", "incomplete", "attention", "not_yours"]
    summary: str
    #: Who owns the next step: a display name or a role, never a contact detail.
    next_owner: str | None
    items: list[SetupItem]


class CompanySummary(Strict):
    key: str
    name: str
    timezone: str
    currency: str


class SetupStatus(Strict):
    claimed: bool
    origin: Literal["claimed", "upgraded"] | None
    viewer: Literal["setup", "administrator", "contributor"]
    company: CompanySummary | None
    capabilities: list[str]
    steps: list[SetupStep]


class ClaimRequest(Strict):
    company_key: Key
    company_name: Name
    timezone: Timezone
    currency: Currency
    #: The person claiming confirms they are setting up this company's installation.
    confirm: Literal[True]


class ClaimResult(Strict):
    status: Literal["claimed"]
    company_key: str


# ── organisation ───────────────────────────────────────────────────────────────


class OwnerSummary(Strict):
    #: By name only: the employee ID is not needed to show or change an owner.
    display_name: str
    since: datetime | None


class OrgNode(Strict):
    kind: NodeKind
    key: str
    name: str
    parents: list[str]
    timezone: str | None
    currency: str | None
    trading_day_cutoff: str | None
    opens_on: date | None
    status: Literal["draft", "active", "inactive"]
    revision: int
    owner: OwnerSummary | None
    #: ``owner_inactive`` covers every owner who can no longer act, so a 2.0.0 client keeps
    #: refusing activation; ``ownership_review`` (2.1.0) says which it is.
    ownership: Literal["assigned", "missing", "owner_inactive", "not_required"]
    #: Set while the record needs owner review: the owner was disabled or left (``inactive``),
    #: or their live access no longer covers the record (``access_ended``).
    ownership_review: Literal["inactive", "access_ended"] | None
    may_manage: bool
    updated_at: datetime


class OrgList(Strict):
    nodes: list[OrgNode]


class NodeCreate(Strict):
    kind: CreatableKind
    key: Key
    name: Name
    parents: Annotated[
        list[Annotated[str, Field(pattern=r"^[a-z_]{4,16}:[a-z0-9][a-z0-9-]{0,62}$")]],
        Field(min_length=1, max_length=3),
    ]
    timezone: Timezone | None = None
    currency: Currency | None = None
    trading_day_cutoff: Cutoff | None = None
    opens_on: date | None = None
    reason: Reason


class NodeSaved(Strict):
    kind: str
    key: str
    revision: int
    created: bool


class NodeUpdate(Strict):
    expected_revision: Revision
    name: Name
    timezone: Timezone | None = None
    currency: Currency | None = None
    trading_day_cutoff: Cutoff | None = None
    opens_on: date | None = None
    status: Literal["draft", "active", "inactive"]
    reason: Reason


class OwnerAssign(Strict):
    expected_revision: Revision
    #: From the owner picker for this record (``findOrganisationOwners``).
    owner_selection: OrgOwnerSelection
    reason: Reason


class PeopleLookup(Strict):
    """A search within a purpose-bound list (never the directory)."""

    query: Annotated[str, Field(max_length=60)] = ""
    limit: Annotated[int, Field(ge=1, le=25)] = 10


class OwnerHistoryEntry(Strict):
    owner: str
    assigned_at: datetime
    ended_at: datetime | None
    reason: str


class OwnerHistory(Strict):
    entries: list[OwnerHistoryEntry]


# ── people and access ──────────────────────────────────────────────────────────


class Person(Strict):
    #: The employee ID for a directory reader; the ``ga_`` selection it was reached by for a
    #: delegated administrator, who never learns the ID.
    employee_id: str
    display_name: str
    #: Absent when the person was reached through the scoped assignee lookup.
    role_label: str | None
    status: Literal["active", "disabled", "exited", "pending"]
    is_self: bool
    is_administrator: bool


class RoleTemplateView(Strict):
    key: str
    title: str
    description: str
    capabilities: list[str]
    scope_kinds: list[str]


class People(Strict):
    people: list[Person]
    roles: list[RoleTemplateView]


class AccessGrantView(Strict):
    grant_id: str
    capability: str
    scope_kind: str
    scope_key: str
    scope_name: str
    role: str | None
    reason: str | None
    granted_by: str | None
    granted_at: datetime
    valid_until: datetime | None
    live: bool
    #: Why the person has it, in words: who granted it, when, as which role, for what reason.
    why: str


class PersonAccess(Strict):
    employee: Person
    grants: list[AccessGrantView]
    effective: list[str]


class AccessChange(Strict):
    action: Literal["assign", "expire", "revoke"]
    role: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")] | None = None
    scope_kind: NodeKind | None = None
    scope_key: Key | None = None
    valid_until: datetime | None = None
    grant_ids: Annotated[list[Uuid], Field(max_length=20)] = []
    reason: Reason


class AccessChanged(Strict):
    changed: int


# ── source mappings ────────────────────────────────────────────────────────────


class MappingRowView(Strict):
    line: int
    source_code: str
    destination_kind: str | None
    destination_key: str | None
    destination_name: str | None
    effective_from: str | None
    effective_to: str | None
    exclude_reason: str | None
    status: Literal["mapped", "unmapped", "ambiguous", "invalid", "excluded"]
    reason: str
    apply: bool


class MappingPreviewRequest(Strict):
    source: Source
    account: Key
    csv: Annotated[str, Field(min_length=1, max_length=32_768)]


class MappingPreview(Strict):
    batch_id: str
    source: str
    account: str
    digest: str
    base_revision: int
    reviewer: str | None
    expires_at: datetime
    rows: list[MappingRowView]
    summary: dict[str, int]


class MappingConfirm(Strict):
    digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    reason: Reason


class MappingConfirmed(Strict):
    outcome: Literal["confirmed", "already_confirmed"]
    applied: int
    revision: int


class MappingDecision(Strict):
    source: Source
    account: Key
    source_code: Code
    destination_kind: Literal["outlet", "kitchen", "project"]
    destination_key: Key
    effective_from: date
    expected_revision: Revision
    reason: Reason


class MappingDecided(Strict):
    revision: int


class MappingEntry(Strict):
    source_code: str
    decision: Literal["mapped", "excluded"]
    destination_kind: str | None
    destination_key: str | None
    destination_name: str | None
    effective_from: date
    effective_to: date | None
    exclude_reason: str | None
    revision: int
    decided_by: str | None
    decided_at: datetime
    reason: str


class OpenCode(Strict):
    source_code: str
    first_seen: date
    last_seen: date
    lines: int
    reviewer: str | None


class MappingSourceView(Strict):
    source: str
    account: str
    revision: int
    reviewer: str | None
    mappings: list[MappingEntry]
    open_codes: list[OpenCode]


class Destination(Strict):
    kind: str
    key: str
    name: str
    status: str


class Mappings(Strict):
    sources: list[MappingSourceView]
    destinations: list[Destination]
    may_review: bool
    #: False for someone who sees amounts only (a finance reviewer): codes and mappings are
    #: then left out, so empty lists mean "not shown", not "nothing to map".
    may_read_metadata: bool
    may_view_amounts: bool


class ReconciliationLine(Strict):
    currency: str
    eligible: str
    unmapped: str
    excluded: str
    eligible_lines: int
    unmapped_lines: int
    excluded_lines: int


class Reconciliation(Strict):
    source: str
    account: str
    revision: int
    coverage: Literal["complete", "incomplete", "no_records"]
    lines: list[ReconciliationLine]
    note: str


# ── connections ────────────────────────────────────────────────────────────────


class RoutedOutlet(Strict):
    outlet_key: Key
    route_key: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")] | None = None


class OperationView(Strict):
    key: str
    label: str
    allowed: bool
    #: Always false in this phase: no live provider operation is available yet.
    live_available: bool
    explanation: str


class Readiness(Strict):
    #: An operational connection always has an eligible, accountable owner.
    owner: OwnerState
    mapping: Literal["ready", "needs_mapping"]
    local_check: Literal["verified", "not_checked", "expired", "failed", "unavailable"]
    provider: Literal["not_verified"]


class ConnectionOwner(Strict):
    display_name: str


class ConnectionView(Strict):
    connection_id: str
    provider: Provider
    provider_label: str
    provider_account_id: str
    display_name: str
    parent_kind: str
    parent_key: str
    #: The accountable owner by name only (never their employee ID).
    owner: ConnectionOwner | None
    #: ``missing`` (none) or ``review`` (no longer eligible): checks, readiness, enabling and
    #: use wait for an eligible owner.
    owner_state: OwnerState
    operations: list[OperationView]
    routing: Literal["single_outlet", "brand", "explicit"]
    outlets: list[RoutedOutlet]
    state: Literal[
        "draft",
        "needs_mapping",
        "ready_local",
        "owner_required",
        "needs_reauth",
        "disabled",
        "revoked",
    ]
    revision: int
    credential_label: str | None
    authorised_until: datetime | None
    last_verified_at: datetime | None
    last_sync_at: datetime | None
    sync_label: str
    readiness: Readiness
    failure: str | None
    updated_at: datetime


class ConnectionReviewItem(Strict):
    review_id: str
    provider: Provider
    provider_account_id: str
    reason: Literal["unknown_account", "ambiguous_scope"]
    found_at: datetime
    scope_kind: str
    scope_key: str


class ProviderView(Strict):
    key: Provider
    label: str
    may_manage: bool
    operations: list[OperationView]


class Connections(Strict):
    connections: list[ConnectionView]
    reviews: list[ConnectionReviewItem]
    providers: list[ProviderView]


class ConnectionCreate(Strict):
    provider: Provider
    provider_account_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")]
    display_name: Annotated[str, Field(min_length=1, max_length=120)]
    parent_kind: Literal["company", "brand"]
    parent_key: Key
    #: From the owner picker for this draft's scope; none leaves the connection unowned.
    owner_selection: SelectionId | None = None
    allowed_operations: Annotated[list[str], Field(max_length=8)] = []
    routing: Literal["single_outlet", "brand", "explicit"]
    outlets: Annotated[list[RoutedOutlet], Field(max_length=20)] = []
    credential_id: Uuid | None = None
    reason: Reason


class ConnectionUpdate(Strict):
    expected_revision: Revision
    display_name: Annotated[str, Field(min_length=1, max_length=120)]
    parent_kind: Literal["company", "brand"]
    parent_key: Key
    #: keep the current owner, clear it, or set the one ``owner_selection`` names.
    owner_action: Literal["keep", "clear", "set"] = "keep"
    owner_selection: SelectionId | None = None
    allowed_operations: Annotated[list[str], Field(max_length=8)] = []
    routing: Literal["single_outlet", "brand", "explicit"]
    outlets: Annotated[list[RoutedOutlet], Field(max_length=20)] = []
    reason: Reason


class ConnectionSaved(Strict):
    connection_id: str
    revision: int
    state: str


class ConnectionStateChange(Strict):
    expected_revision: Revision
    state: Literal["disabled", "enabled", "revoked"]
    reason: Reason


class ConnectionReauthorise(Strict):
    expected_revision: Revision
    credential_id: Uuid
    reason: Reason


class ConnectionCheck(Strict):
    outcome: Literal["ok", "expired", "failed", "unavailable", "stale", "owner_required"]
    state: str
    revision: int
    message: str


class CredentialChoice(Strict):
    credential_id: str
    provider_account_id: str
    label: str


class CredentialChoices(Strict):
    choices: list[CredentialChoice]


class OwnerCandidatesRequest(Strict):
    """The draft scope to find an owner for (validated before any lookup)."""

    provider: Provider
    #: An existing connection being edited; absent for a new one.
    connection_id: Uuid | None = None
    parent_kind: Literal["company", "brand"]
    parent_key: Key
    outlets: Annotated[list[Key], Field(max_length=20)] = []
    query: Annotated[str, Field(max_length=60)] = ""
    limit: Annotated[int, Field(ge=1, le=25)] = 10


class OwnerCandidate(Strict):
    selection_id: str
    display_name: str
    #: Only when another candidate has the same name: the place their access covers.
    label: str | None


class OwnerCandidates(Strict):
    candidates: list[OwnerCandidate]
    #: More people match: narrow the search (no total is given).
    truncated: bool


class Assignee(Strict):
    #: A ``ga_`` selection: usable only as the person in this session's access requests.
    selection_id: str
    display_name: str
    #: Only when another person in the caller's scope has the same name: where their access is.
    label: str | None


class Assignees(Strict):
    candidates: list[Assignee]
    truncated: bool
    #: The role templates, so a delegated administrator (who has no directory) can assign.
    roles: list[RoleTemplateView]
