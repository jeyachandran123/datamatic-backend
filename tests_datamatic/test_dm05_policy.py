"""DM-05 policy tests: onboarding, ownership, mapping and connection administration.

The 83 DM-04 rows stay in ``test_dm04_policy``. This file adds the capabilities DM-05
introduces, each with allowed and denied rows, and the invariants of the role templates the
setup screens offer. The database enforces the same rules again (``test_dm05_db``); these are
the decision rules in isolation, against a synthetic organisation with no real names.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.datamatic.identity.capabilities import ACTING_KINDS, CATALOGUE
from app.datamatic.identity.policy import (
    Decision,
    Grant,
    Hierarchy,
    Node,
    PolicyService,
    Resource,
    Subject,
)
from app.datamatic.onboarding.catalogue import (
    LIVE_UNAVAILABLE,
    OPERATIONS,
    PROVIDER_CAPABILITY,
    PROVIDERS,
    ROLES,
    SETUP_CAPABILITIES,
)

AT = datetime(2026, 12, 23, 4, 0, tzinfo=UTC)

# company co ─ market sg ─ outlets north, east, west (brand b-one: north, east; b-two: west)
#            ├ legal entities le-1 (north, east), le-2 (west)
#            └ accounts: fb-north (Facebook page), gbp-west (Business Profile), wa-one
HIERARCHY = Hierarchy.of(
    [
        Node("co", "company"),
        Node("sg", "market", ("co",)),
        Node("b-one", "brand", ("co",)),
        Node("b-two", "brand", ("co",)),
        Node("le-1", "legal_entity", ("co",)),
        Node("le-2", "legal_entity", ("co",)),
        Node("north", "outlet", ("sg", "b-one", "le-1")),
        Node("east", "outlet", ("sg", "b-one", "le-1")),
        Node("west", "outlet", ("sg", "b-two", "le-2")),
        Node("pj-1", "project", ("co",)),
        Node("fb-north", "business_account", ("north",)),
        Node("gbp-west", "business_account", ("west",)),
        Node("wa-one", "business_account", ("b-one",)),
        Node("mb-finance", "business_account", ("co",)),
    ]
)
POLICY = PolicyService(HIERARCHY)


def holder(name: str, role: str, scope: str, *, active: bool = True) -> Subject:
    """A subject holding exactly one role template's grants at one scope."""
    template = ROLES[role]
    grants = tuple(Grant(c, scope) for c in template.capabilities)
    return Subject(name, "employee", active, grants)


def employee(name: str, *grants: tuple[str, str]) -> Subject:
    return Subject(name, "employee", True, tuple(Grant(c, s) for c, s in grants))


ADMIN = holder("first-admin", "administrator", "co")
DELEGATE = holder("delegate-b-one", "delegated_administrator", "b-one")
IT = holder("it-admin", "it_administrator", "co")
STEWARD = holder("data-steward", "data_steward", "co")
FINANCE = holder("finance-reviewer", "finance_reviewer", "co")
MANAGER = holder("manager-north", "outlet_manager", "north")
FORMER = holder("former-owner", "administrator", "co", active=False)
SERVICE = Subject("n8n-service", "service", True, (Grant("organisation.manage", "co"),))


def res(kind: str, scope: str) -> Resource:
    return Resource(kind, "r-1", scope)


def decide(subject: Subject, action: str, resource: Resource) -> Decision:
    return POLICY.decide(subject, action, resource, at=AT)


Row = tuple[str, str, Subject, str, Resource, tuple[str, ...], str]

DM05_MATRIX: list[Row] = [
    # access.administrators.manage: company scope only, never delegated.
    (
        "access",
        "administrator manages administrators",
        ADMIN,
        "access.administrators.manage",
        res("administrator", "co"),
        (),
        "allowed",
    ),
    (
        "access",
        "delegated administrator cannot create administrators",
        DELEGATE,
        "access.administrators.manage",
        res("administrator", "co"),
        (),
        "no_grant",
    ),
    (
        "access",
        "IT administrator cannot create administrators",
        IT,
        "access.administrators.manage",
        res("administrator", "co"),
        (),
        "no_grant",
    ),
    (
        "access",
        "a deactivated former administrator keeps nothing",
        FORMER,
        "access.administrators.manage",
        res("administrator", "co"),
        (),
        "subject_inactive",
    ),
    # organisation.manage
    (
        "onboarding",
        "administrator edits an outlet record",
        ADMIN,
        "organisation.manage",
        res("organisation", "west"),
        (),
        "allowed",
    ),
    (
        "onboarding",
        "delegated administrator edits a record in their brand",
        DELEGATE,
        "organisation.manage",
        res("organisation", "north"),
        (),
        "allowed",
    ),
    (
        "onboarding",
        "delegated administrator cannot edit another brand",
        DELEGATE,
        "organisation.manage",
        res("organisation", "west"),
        (),
        "no_grant",
    ),
    (
        "onboarding",
        "an outlet manager cannot edit the organisation",
        MANAGER,
        "organisation.manage",
        res("organisation", "north"),
        (),
        "no_grant",
    ),
    (
        "onboarding",
        "a service identity cannot edit the organisation",
        SERVICE,
        "organisation.manage",
        res("organisation", "north"),
        (),
        "not_an_employee",
    ),
    # mapping.review
    (
        "onboarding",
        "data steward confirms a mapping",
        STEWARD,
        "mapping.review",
        res("mapping", "east"),
        (),
        "allowed",
    ),
    (
        "onboarding",
        "IT administrator cannot confirm mappings",
        IT,
        "mapping.review",
        res("mapping", "east"),
        (),
        "no_grant",
    ),
    (
        "onboarding",
        "a manager cannot confirm mappings by editing a request",
        MANAGER,
        "mapping.review",
        res("mapping", "north"),
        (),
        "no_grant",
    ),
    # mapping.metadata.read
    (
        "onboarding",
        "data steward reads mapping metadata",
        STEWARD,
        "mapping.metadata.read",
        res("mapping", "west"),
        (),
        "allowed",
    ),
    (
        "onboarding",
        "finance reviewer does not read mapping metadata",
        FINANCE,
        "mapping.metadata.read",
        res("mapping", "west"),
        (),
        "no_grant",
    ),
    # mapping.reconcile.view (amounts)
    (
        "onboarding",
        "finance reviewer sees reconciliation amounts",
        FINANCE,
        "mapping.reconcile.view",
        res("reconciliation", "le-1"),
        (),
        "allowed",
    ),
    (
        "onboarding",
        "data steward sees metadata only, never amounts",
        STEWARD,
        "mapping.reconcile.view",
        res("reconciliation", "le-1"),
        (),
        "no_grant",
    ),
    (
        "onboarding",
        "administrator does not see amounts",
        ADMIN,
        "mapping.reconcile.view",
        res("reconciliation", "co"),
        (),
        "no_grant",
    ),
    # social.source.manage (Facebook Pages, Google Business Profile)
    (
        "social",
        "IT administrator configures a Facebook page connection",
        IT,
        "social.source.manage",
        res("connection", "fb-north"),
        (),
        "allowed",
    ),
    (
        "social",
        "IT administrator configures a Business Profile connection",
        IT,
        "social.source.manage",
        res("connection", "gbp-west"),
        (),
        "allowed",
    ),
    (
        "social",
        "IT administrator cannot read the page's items",
        IT,
        "social.item.view",
        res("social_item", "fb-north"),
        (),
        "no_grant",
    ),
    (
        "social",
        "a manager cannot administer the page connection",
        MANAGER,
        "social.source.manage",
        res("connection", "fb-north"),
        (),
        "no_grant",
    ),
    (
        "social",
        "the administrator holds no connection rights by default",
        ADMIN,
        "social.source.manage",
        res("connection", "gbp-west"),
        (),
        "no_grant",
    ),
    # Connection administration never reads business content.
    (
        "whatsapp",
        "IT administrator cannot read WhatsApp conversations",
        IT,
        "whatsapp.conversation.read",
        res("conversation", "wa-one"),
        (),
        "no_grant",
    ),
    (
        "mail",
        "IT administrator cannot read finance mail",
        IT,
        "mail.thread.read",
        res("thread", "mb-finance"),
        (),
        "no_grant",
    ),
]


@pytest.mark.parametrize(
    "feature, case, subject, action, resource, fields, expected",
    DM05_MATRIX,
    ids=[f"{r[0]}: {r[1]}" for r in DM05_MATRIX],
)
def test_dm05_permission_matrix(
    feature: str,
    case: str,
    subject: Subject,
    action: str,
    resource: Resource,
    fields: tuple[str, ...],
    expected: str,
) -> None:
    decision = POLICY.decide(subject, action, resource, at=AT, fields=fields)
    assert decision.reason == expected, case
    assert bool(decision) is (expected == "allowed")


DM05_CAPABILITIES = (
    "access.administrators.manage",
    "organisation.manage",
    "mapping.review",
    "mapping.metadata.read",
    "mapping.reconcile.view",
    "social.source.manage",
)


def test_every_dm05_capability_has_allowed_and_denied_rows() -> None:
    for cap in DM05_CAPABILITIES:
        assert cap in CATALOGUE, cap
        reasons = {r[6] for r in DM05_MATRIX if r[3] == cap}
        assert "allowed" in reasons and reasons - {"allowed"}, cap


def test_the_matrix_covers_every_onboarding_capability() -> None:
    covered = {r[3] for r in DM05_MATRIX}
    for cap in CATALOGUE.values():
        if cap.feature == "onboarding":
            assert cap.id in covered, cap.id


# ── role templates ───────────────────────────────────────────────────────────


def test_role_templates_name_only_catalogued_capabilities_at_allowed_scopes() -> None:
    for role in ROLES.values():
        assert role.capabilities, role.key
        for cap_id in role.capabilities:
            cap = CATALOGUE[cap_id]
            assert not cap.deferred, (role.key, cap_id)
            for kind in role.scope_kinds:
                assert kind in cap.scopes, (role.key, cap_id, kind)


def test_the_administrator_template_is_administrative_only() -> None:
    # The first administrator gets administrative scope only: no business content, no
    # financial figures, no message reading and no connection rights.
    admin = ROLES["administrator"]
    for cap_id in admin.capabilities:
        cap = CATALOGUE[cap_id]
        assert cap.feature in {"access", "audit", "onboarding"}, cap_id
        assert cap.kind in {"admin", "manage", "metadata"}, cap_id
    assert "mapping.reconcile.view" not in admin.capabilities
    assert not {c for c in admin.capabilities if c.startswith(("today.", "finance."))}


def test_only_the_administrator_template_can_create_administrators() -> None:
    holders = {r.key for r in ROLES.values() if "access.administrators.manage" in r.capabilities}
    assert holders == {"administrator"}
    assert ROLES["administrator"].scope_kinds == ("company",)


def test_the_it_template_configures_without_reading_content() -> None:
    it = ROLES["it_administrator"]
    for cap_id in it.capabilities:
        # Connection-like resources only (a WhatsApp connection, a mailbox, a professional
        # account, a page or profile connection), never threads, messages or figures.
        assert CATALOGUE[cap_id].resource in {"connection", "mailbox", "account"}, cap_id
        assert CATALOGUE[cap_id].kind == "manage", cap_id


def test_the_steward_template_sees_metadata_not_amounts() -> None:
    steward = ROLES["data_steward"]
    assert "mapping.reconcile.view" not in steward.capabilities
    assert {CATALOGUE[c].kind for c in steward.capabilities} <= {"manage", "metadata"}


def test_setup_capabilities_are_catalogued() -> None:
    assert SETUP_CAPABILITIES <= set(CATALOGUE)


# ── providers ──────────────────────────────────────────────────────────────────


def test_every_provider_has_a_manage_capability_and_operations() -> None:
    assert set(PROVIDERS) == {
        "whatsapp",
        "gmail",
        "outlook",
        "instagram",
        "facebook_page",
        "google_business_profile",
    }
    for provider in PROVIDERS:
        cap = CATALOGUE[PROVIDER_CAPABILITY[provider]]
        assert cap.resource in {"connection", "mailbox", "account"}, provider
        assert cap.kind in ACTING_KINDS
        assert OPERATIONS[provider], provider


def test_live_operations_are_unavailable_in_dm05() -> None:
    # No provider adapter exists yet: every live operation stays disabled with a reason.
    for provider in PROVIDERS:
        assert "DM-05" in LIVE_UNAVAILABLE[provider], provider


def test_an_expired_or_future_grant_never_authorises_setup_work() -> None:
    expired = Subject(
        "steward-old",
        "employee",
        True,
        (Grant("mapping.review", "co", valid_until=AT - timedelta(minutes=1)),),
    )
    future = Subject(
        "steward-new",
        "employee",
        True,
        (Grant("mapping.review", "co", valid_from=AT + timedelta(days=1)),),
    )
    revoked = Subject(
        "steward-revoked", "employee", True, (Grant("mapping.review", "co", revoked=True),)
    )
    for subject in (expired, future, revoked):
        assert decide(subject, "mapping.review", res("mapping", "north")).reason == "no_grant"
