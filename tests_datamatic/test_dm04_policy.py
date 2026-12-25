"""DM-04 policy tests: the permission model for Release 1, against synthetic resources.

These are *policy tests*. WhatsApp, Gmail/Outlook, Instagram, social monitoring,
marketing and AI dashboards have no endpoints yet; their connectors, screens and
dashboard generation belong to later phases. What is proven here is the decision
logic each of those endpoints must call: every case is executable and has both an
allowed and a denied result. Nothing here claims a connector is integrated.

Synthetic organisation (no real names):

    company co ─ market sg ─ outlets tampines, jurong-east, orchard
               ├ brands b-alpha (tampines, jurong-east), b-beta (orchard)
               ├ legal entities le-1 (tampines, jurong-east), le-2 (orchard)
               ├ kitchen ck-1, project pj-1
               └ business accounts: WhatsApp wa-alpha / wa-beta, mailboxes mb-buying /
                 mb-finance, Instagram ig-alpha / ig-beta, Facebook page fb-tampines,
                 Google Business Profile gbp-tampines / gbp-orchard
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.datamatic.identity.capabilities import ACTING_KINDS, CATALOGUE, FEATURES
from app.datamatic.identity.policy import (
    ActionPolicy,
    Approval,
    Dashboard,
    DashboardPolicy,
    Decision,
    Draft,
    Grant,
    Hierarchy,
    Node,
    PolicyService,
    Resource,
    Subject,
    Widget,
    is_acting,
)

AT = datetime(2026, 12, 23, 4, 0, tzinfo=UTC)

HIERARCHY = Hierarchy.of(
    [
        Node("co", "company"),
        Node("sg", "market", ("co",)),
        Node("b-alpha", "brand", ("co",)),
        Node("b-beta", "brand", ("co",)),
        Node("le-1", "legal_entity", ("co",)),
        Node("le-2", "legal_entity", ("co",)),
        Node("tampines", "outlet", ("sg", "b-alpha", "le-1")),
        Node("jurong-east", "outlet", ("sg", "b-alpha", "le-1")),
        Node("orchard", "outlet", ("sg", "b-beta", "le-2")),
        Node("ck-1", "kitchen", ("co",)),
        Node("pj-1", "project", ("co",)),
        Node("wa-alpha", "business_account", ("b-alpha",)),
        Node("wa-beta", "business_account", ("b-beta",)),
        Node("mb-buying", "business_account", ("co",)),
        Node("mb-finance", "business_account", ("co",)),
        Node("ig-alpha", "business_account", ("b-alpha",)),
        Node("ig-beta", "business_account", ("b-beta",)),
        Node("fb-tampines", "business_account", ("tampines",)),
        Node("gbp-tampines", "business_account", ("tampines",)),
        Node("gbp-orchard", "business_account", ("orchard",)),
    ]
)
POLICY = PolicyService(HIERARCHY)
ACTIONS = ActionPolicy(POLICY)
DASHBOARDS = DashboardPolicy(POLICY)


def employee(name: str, *grants: tuple[str, str], kind: str = "employee") -> Subject:
    return Subject(name, kind, True, tuple(Grant(c, s) for c, s in grants))  # type: ignore[arg-type]


MANAGER = employee(
    "manager-tampines",
    ("today.read", "tampines"),
    ("purchasing.supplier.read", "tampines"),
    ("social.item.view", "tampines"),
    ("social.item.assign", "tampines"),
    ("social.item.escalate", "tampines"),
    ("social.item.resolve", "tampines"),
    ("marketing.feedback.view", "tampines"),
    ("marketing.feedback.reply.draft", "tampines"),
    ("marketing.launch.acknowledge", "tampines"),
    ("marketing.menu_discrepancy.view", "tampines"),
    ("dashboard.view", "tampines"),
    ("dashboard.drilldown", "tampines"),
)
AREA_MANAGER = employee(
    "area-manager",
    ("today.read", "tampines"),
    ("today.read", "jurong-east"),
    ("social.item.view", "tampines"),
    ("social.item.view", "jurong-east"),
)
EXECUTIVE = employee(
    "executive",
    ("today.aggregate.read", "sg"),
    ("dashboard.view", "sg"),
    ("dashboard.generate", "sg"),
    ("dashboard.create", "sg"),
    ("dashboard.edit", "sg"),
    ("dashboard.save", "sg"),
    ("dashboard.share", "sg"),
    ("dashboard.export", "sg"),
    ("dashboard.schedule", "sg"),
    ("dashboard.drilldown", "sg"),
)
FINANCE = employee(
    "finance",
    ("finance.entity.read", "le-1"),
    ("finance.margin.view", "le-1"),
    ("mail.thread.read", "mb-finance"),
    ("mail.attachment.read", "mb-finance"),
    ("mail.invoice_intake.submit", "mb-finance"),
)
BUYER = employee(
    "buyer",
    ("purchasing.order.read", "tampines"),
    ("purchasing.supplier.read", "tampines"),
    ("mail.thread.read", "mb-buying"),
    ("mail.reply.draft", "mb-buying"),
    ("mail.reply.send", "mb-buying"),
    ("whatsapp.conversation.read", "wa-alpha"),
    ("whatsapp.message.draft", "wa-alpha"),
    ("whatsapp.message.send", "wa-alpha"),
)
PURCHASING_LEAD = employee(
    "purchasing-lead",
    ("mail.thread.read", "mb-buying"),
    ("mail.reply.approve", "mb-buying"),
    ("whatsapp.message.approve", "wa-alpha"),
    ("whatsapp.customer_details.read", "wa-alpha"),
    ("whatsapp.attachment.read", "wa-alpha"),
)
MARKETER = employee(
    "marketer-alpha",
    ("instagram.dm.read", "ig-alpha"),
    ("instagram.comment.read", "ig-alpha"),
    ("instagram.mention.read", "ig-alpha"),
    ("instagram.reply.draft", "ig-alpha"),
    ("instagram.dm.send", "ig-alpha"),
    ("marketing.feedback.view", "b-alpha"),
    ("marketing.feedback.reply.draft", "b-alpha"),
    ("marketing.campaign.manage", "b-alpha"),
    ("marketing.launch.manage", "b-alpha"),
    ("marketing.publication.verify", "b-alpha"),
    ("social.item.view", "b-alpha"),
    ("social.item.view", "ig-alpha"),
)
MARKETING_LEAD = employee(
    "marketing-lead",
    ("instagram.reply.approve", "ig-alpha"),
    ("instagram.comment.publish", "ig-alpha"),
    ("marketing.feedback.reply.approve", "b-alpha"),
    ("marketing.feedback.reply.publish", "b-alpha"),
    ("social.reply.send", "b-alpha"),
    ("social.reply.send", "fb-tampines"),
)
ANALYST = employee(
    "marketing-analyst",
    ("marketing.campaign.analytics.view", "b-alpha"),
    ("marketing.menu_discrepancy.view", "b-alpha"),
    ("marketing.menu_discrepancy.resolve", "b-alpha"),
)
COST_ANALYST = employee(
    "cost-analyst",
    ("marketing.campaign.analytics.view", "b-alpha"),
    ("marketing.costs.view", "b-alpha"),
    ("finance.margin.view", "b-alpha"),
)
IT_ADMIN = employee(
    "it-admin",
    ("whatsapp.connection.manage", "co"),
    ("mail.mailbox.manage", "co"),
    ("instagram.account.manage", "co"),
)
AUDITOR = employee("auditor", ("audit.metadata.read", "co"))
ACCESS_ADMIN = employee("access-admin", ("access.grants.manage", "sg"))
CUSTOMER = employee("customer-1", ("whatsapp.conversation.read", "wa-alpha"), kind="customer")
SUPPLIER = employee("supplier-1", ("mail.thread.read", "mb-buying"), kind="supplier")
N8N = employee(
    "n8n-service",
    ("connector.job.run", "wa-alpha"),
    ("dashboard.view", "co"),
    ("today.read", "co"),
    kind="service",
)
DISABLED = replace(MANAGER, id="disabled-manager", active=False)


def res(kind: str, scope: str, *also: str, rid: str = "r-1") -> Resource:
    return Resource(kind, rid, scope, also)


def decide(subject: Subject, action: str, resource: Resource, **kw: object) -> Decision:
    return POLICY.decide(subject, action, resource, at=AT, **kw)  # type: ignore[arg-type]


# ── the matrix: (feature, case, subject, action, resource, fields, expected reason) ────
# Every feature has allowed rows and denied rows. "allowed" is the only allowing reason.

Row = tuple[str, str, Subject, str, Resource, tuple[str, ...], str]

MATRIX: list[Row] = [
    # 1. WhatsApp Business
    (
        "whatsapp",
        "IT admin manages the connection",
        IT_ADMIN,
        "whatsapp.connection.manage",
        res("connection", "wa-alpha"),
        (),
        "allowed",
    ),
    (
        "whatsapp",
        "IT admin cannot read conversations",
        IT_ADMIN,
        "whatsapp.conversation.read",
        res("conversation", "wa-alpha"),
        (),
        "no_grant",
    ),
    (
        "whatsapp",
        "buyer reads a conversation in their account",
        BUYER,
        "whatsapp.conversation.read",
        res("conversation", "wa-alpha"),
        (),
        "allowed",
    ),
    (
        "whatsapp",
        "buyer cannot read another brand's account",
        BUYER,
        "whatsapp.conversation.read",
        res("conversation", "wa-beta"),
        (),
        "no_grant",
    ),
    (
        "whatsapp",
        "customer details need their own grant",
        BUYER,
        "whatsapp.conversation.read",
        res("conversation", "wa-alpha"),
        ("customer_phone",),
        "field_not_granted",
    ),
    (
        "whatsapp",
        "lead with customer-details grant may see them",
        PURCHASING_LEAD,
        "whatsapp.customer_details.read",
        res("customer_details", "wa-alpha"),
        (),
        "allowed",
    ),
    (
        "whatsapp",
        "attachments are separate from conversations",
        BUYER,
        "whatsapp.attachment.read",
        res("attachment", "wa-alpha"),
        (),
        "no_grant",
    ),
    (
        "whatsapp",
        "lead reads attachments",
        PURCHASING_LEAD,
        "whatsapp.attachment.read",
        res("attachment", "wa-alpha"),
        (),
        "allowed",
    ),
    (
        "whatsapp",
        "buyer drafts",
        BUYER,
        "whatsapp.message.draft",
        res("message", "wa-alpha"),
        (),
        "allowed",
    ),
    (
        "whatsapp",
        "drafting does not grant approval",
        BUYER,
        "whatsapp.message.approve",
        res("message", "wa-alpha"),
        (),
        "no_grant",
    ),
    (
        "whatsapp",
        "a customer is not an employee",
        CUSTOMER,
        "whatsapp.conversation.read",
        res("conversation", "wa-alpha"),
        (),
        "not_an_employee",
    ),
    (
        "whatsapp",
        "n8n runs connector jobs",
        N8N,
        "connector.job.run",
        res("connector_job", "wa-alpha"),
        (),
        "allowed",
    ),
    (
        "whatsapp",
        "an employee cannot act as the connector",
        BUYER,
        "connector.job.run",
        res("connector_job", "wa-alpha"),
        (),
        "service_only",
    ),
    # 2. Gmail and Outlook
    (
        "mail",
        "buyer reads threads in the buying mailbox",
        BUYER,
        "mail.thread.read",
        res("thread", "mb-buying"),
        (),
        "allowed",
    ),
    (
        "mail",
        "one mailbox does not unlock another",
        BUYER,
        "mail.thread.read",
        res("thread", "mb-finance"),
        (),
        "no_grant",
    ),
    (
        "mail",
        "finance reads invoice attachments in its mailbox",
        FINANCE,
        "mail.attachment.read",
        res("attachment", "mb-finance"),
        (),
        "allowed",
    ),
    (
        "mail",
        "thread access does not open attachments",
        BUYER,
        "mail.attachment.read",
        res("attachment", "mb-buying"),
        (),
        "no_grant",
    ),
    (
        "mail",
        "finance submits invoice intake",
        FINANCE,
        "mail.invoice_intake.submit",
        res("invoice_intake", "mb-finance"),
        (),
        "allowed",
    ),
    (
        "mail",
        "reading does not submit invoices",
        BUYER,
        "mail.invoice_intake.submit",
        res("invoice_intake", "mb-buying"),
        (),
        "no_grant",
    ),
    (
        "mail",
        "reading does not reply",
        FINANCE,
        "mail.reply.draft",
        res("reply", "mb-finance"),
        (),
        "no_grant",
    ),
    (
        "mail",
        "IT admin configures mailboxes",
        IT_ADMIN,
        "mail.mailbox.manage",
        res("mailbox", "mb-finance"),
        (),
        "allowed",
    ),
    (
        "mail",
        "IT admin cannot read mail",
        IT_ADMIN,
        "mail.thread.read",
        res("thread", "mb-finance"),
        (),
        "no_grant",
    ),
    (
        "mail",
        "a supplier gets no employee rights",
        SUPPLIER,
        "mail.thread.read",
        res("thread", "mb-buying"),
        (),
        "not_an_employee",
    ),
    # 3. Instagram
    (
        "instagram",
        "marketer reads DMs on their account",
        MARKETER,
        "instagram.dm.read",
        res("direct_message", "ig-alpha"),
        (),
        "allowed",
    ),
    (
        "instagram",
        "scoped by professional account",
        MARKETER,
        "instagram.dm.read",
        res("direct_message", "ig-beta"),
        (),
        "no_grant",
    ),
    (
        "instagram",
        "comments read separately",
        MARKETER,
        "instagram.comment.read",
        res("comment", "ig-alpha"),
        (),
        "allowed",
    ),
    (
        "instagram",
        "analyst cannot read mentions",
        ANALYST,
        "instagram.mention.read",
        res("mention", "ig-alpha"),
        (),
        "no_grant",
    ),
    (
        "instagram",
        "marketer sends a private reply",
        MARKETER,
        "instagram.dm.send",
        res("private_reply", "ig-alpha"),
        (),
        "allowed",
    ),
    (
        "instagram",
        "private send never publishes publicly",
        MARKETER,
        "instagram.comment.publish",
        res("public_reply", "ig-alpha"),
        (),
        "no_grant",
    ),
    (
        "instagram",
        "lead publishes a public comment",
        MARKETING_LEAD,
        "instagram.comment.publish",
        res("public_reply", "ig-alpha"),
        (),
        "allowed",
    ),
    (
        "instagram",
        "public publishing does not send DMs",
        MARKETING_LEAD,
        "instagram.dm.send",
        res("private_reply", "ig-alpha"),
        (),
        "no_grant",
    ),
    (
        "instagram",
        "marketer drafts a reply",
        MARKETER,
        "instagram.reply.draft",
        res("reply", "ig-alpha"),
        (),
        "allowed",
    ),
    (
        "instagram",
        "drafting does not approve",
        MARKETER,
        "instagram.reply.approve",
        res("reply", "ig-alpha"),
        (),
        "no_grant",
    ),
    (
        "instagram",
        "IT admin connects accounts without content",
        IT_ADMIN,
        "instagram.account.manage",
        res("account", "ig-alpha"),
        (),
        "allowed",
    ),
    (
        "instagram",
        "IT admin reads no DMs",
        IT_ADMIN,
        "instagram.dm.read",
        res("direct_message", "ig-alpha"),
        (),
        "no_grant",
    ),
    # 4. Social monitoring (Instagram, Facebook Pages, Google Business Profile reviews)
    (
        "social",
        "manager views their outlet's reviews",
        MANAGER,
        "social.item.view",
        res("social_item", "gbp-tampines"),
        (),
        "allowed",
    ),
    (
        "social",
        "manager views their outlet's Facebook page",
        MANAGER,
        "social.item.view",
        res("social_item", "fb-tampines"),
        (),
        "allowed",
    ),
    (
        "social",
        "outlet boundary holds",
        MANAGER,
        "social.item.view",
        res("social_item", "gbp-orchard"),
        (),
        "no_grant",
    ),
    (
        "social",
        "manager assigns",
        MANAGER,
        "social.item.assign",
        res("social_item", "gbp-tampines"),
        (),
        "allowed",
    ),
    (
        "social",
        "manager escalates",
        MANAGER,
        "social.item.escalate",
        res("social_item", "gbp-tampines"),
        (),
        "allowed",
    ),
    (
        "social",
        "manager resolves",
        MANAGER,
        "social.item.resolve",
        res("social_item", "gbp-tampines"),
        (),
        "allowed",
    ),
    (
        "social",
        "viewing does not assign",
        AREA_MANAGER,
        "social.item.assign",
        res("social_item", "gbp-tampines"),
        (),
        "no_grant",
    ),
    (
        "social",
        "resolving does not reply",
        MANAGER,
        "social.reply.send",
        res("social_reply", "gbp-tampines"),
        (),
        "no_grant",
    ),
    (
        "social",
        "marketer sees Instagram items for their account",
        MARKETER,
        "social.item.view",
        res("social_item", "ig-alpha"),
        (),
        "allowed",
    ),
    (
        "social",
        "account boundary holds",
        MARKETER,
        "social.item.view",
        res("social_item", "ig-beta"),
        (),
        "no_grant",
    ),
    # 5. Marketing (MKT-01..04)
    (
        "marketing",
        "MKT-01 view feedback for the brand",
        MARKETER,
        "marketing.feedback.view",
        res("feedback", "tampines"),
        (),
        "allowed",
    ),
    (
        "marketing",
        "MKT-01 other brand's feedback",
        MARKETER,
        "marketing.feedback.view",
        res("feedback", "orchard"),
        (),
        "no_grant",
    ),
    (
        "marketing",
        "MKT-01 publication verified",
        MARKETER,
        "marketing.publication.verify",
        res("publication", "b-alpha"),
        (),
        "allowed",
    ),
    (
        "marketing",
        "MKT-02 campaign manager cannot see analytics",
        MARKETER,
        "marketing.campaign.analytics.view",
        res("campaign_analytics", "b-alpha"),
        (),
        "no_grant",
    ),
    (
        "marketing",
        "MKT-02 analyst sees analytics",
        ANALYST,
        "marketing.campaign.analytics.view",
        res("campaign_analytics", "b-alpha"),
        (),
        "allowed",
    ),
    (
        "marketing",
        "MKT-02 analytics cannot manage campaigns",
        ANALYST,
        "marketing.campaign.manage",
        res("campaign", "b-alpha"),
        (),
        "no_grant",
    ),
    (
        "marketing",
        "MKT-02 costs need explicit access",
        ANALYST,
        "marketing.campaign.analytics.view",
        res("campaign_analytics", "b-alpha"),
        ("cost",),
        "field_not_granted",
    ),
    (
        "marketing",
        "MKT-02 margins need explicit access",
        ANALYST,
        "marketing.campaign.analytics.view",
        res("campaign_analytics", "b-alpha"),
        ("margin",),
        "field_not_granted",
    ),
    (
        "marketing",
        "MKT-02 costs and margins with explicit grants",
        COST_ANALYST,
        "marketing.campaign.analytics.view",
        res("campaign_analytics", "b-alpha"),
        ("cost", "margin"),
        "allowed",
    ),
    (
        "marketing",
        "MKT-01 manager drafts a feedback reply",
        MANAGER,
        "marketing.feedback.reply.draft",
        res("feedback_reply", "tampines"),
        (),
        "allowed",
    ),
    (
        "marketing",
        "MKT-01 drafting does not publish",
        MANAGER,
        "marketing.feedback.reply.publish",
        res("feedback_reply", "tampines"),
        (),
        "no_grant",
    ),
    (
        "marketing",
        "MKT-02 cost analyst sees campaign costs",
        COST_ANALYST,
        "marketing.costs.view",
        res("campaign_costs", "b-alpha"),
        (),
        "allowed",
    ),
    (
        "marketing",
        "MKT-02 analytics alone is not cost access",
        ANALYST,
        "marketing.costs.view",
        res("campaign_costs", "b-alpha"),
        (),
        "no_grant",
    ),
    (
        "marketing",
        "MKT-03 manager views a menu discrepancy",
        MANAGER,
        "marketing.menu_discrepancy.view",
        res("menu_discrepancy", "tampines"),
        (),
        "allowed",
    ),
    (
        "marketing",
        "MKT-03 analyst resolves a menu discrepancy",
        ANALYST,
        "marketing.menu_discrepancy.resolve",
        res("menu_discrepancy", "tampines"),
        (),
        "allowed",
    ),
    (
        "marketing",
        "MKT-03 manager views but cannot resolve",
        MANAGER,
        "marketing.menu_discrepancy.resolve",
        res("menu_discrepancy", "tampines"),
        (),
        "no_grant",
    ),
    (
        "marketing",
        "MKT-04 marketer coordinates a launch",
        MARKETER,
        "marketing.launch.manage",
        res("launch", "b-alpha"),
        (),
        "allowed",
    ),
    (
        "marketing",
        "MKT-04 manager acknowledges their task",
        MANAGER,
        "marketing.launch.acknowledge",
        res("launch_task", "tampines"),
        (),
        "allowed",
    ),
    (
        "marketing",
        "MKT-04 manager cannot manage the launch",
        MANAGER,
        "marketing.launch.manage",
        res("launch", "b-alpha"),
        (),
        "no_grant",
    ),
    # 6. AI dashboards
    *[
        (
            "dashboard",
            f"executive may {a}",
            EXECUTIVE,
            f"dashboard.{a}",
            res("dashboard", "sg"),
            (),
            "allowed",
        )
        for a in (
            "generate",
            "view",
            "create",
            "edit",
            "save",
            "drilldown",
            "share",
            "export",
            "schedule",
        )
    ],
    *[
        (
            "dashboard",
            f"viewer may not {a}",
            MANAGER,
            f"dashboard.{a}",
            res("dashboard", "tampines"),
            (),
            "no_grant",
        )
        for a in ("generate", "create", "edit", "save", "share", "export", "schedule")
    ],
    (
        "dashboard",
        "viewer views their outlet",
        MANAGER,
        "dashboard.view",
        res("dashboard", "tampines"),
        (),
        "allowed",
    ),
    (
        "dashboard",
        "n8n gets no employee reporting rights",
        N8N,
        "dashboard.view",
        res("dashboard", "co"),
        (),
        "not_an_employee",
    ),
    (
        "dashboard",
        "a customer gets no reporting rights",
        CUSTOMER,
        "dashboard.view",
        res("dashboard", "tampines"),
        (),
        "not_an_employee",
    ),
]


@pytest.mark.parametrize(
    "feature, case, subject, action, resource, fields, expected",
    MATRIX,
    ids=[f"{r[0]}: {r[1]}" for r in MATRIX],
)
def test_permission_matrix(
    feature: str,
    case: str,
    subject: Subject,
    action: str,
    resource: Resource,
    fields: tuple[str, ...],
    expected: str,
) -> None:
    decision = decide(subject, action, resource, fields=fields)
    assert decision.reason == expected
    assert bool(decision) is (expected == "allowed")


def test_every_feature_has_allowed_and_denied_rows() -> None:
    for feature in FEATURES:
        reasons = {r[6] for r in MATRIX if r[0] == feature}
        assert "allowed" in reasons and reasons - {"allowed"}, feature


def test_every_feature_capability_appears_in_the_matrix_or_an_action_test() -> None:
    # Approve and send capabilities are exercised by the approval tests below. DM-05 adds its
    # own matrix (connection administration for Facebook Pages and Google Business Profile)
    # in its own file; the 83 DM-04 rows above are unchanged.
    from tests_datamatic.test_dm05_policy import DM05_MATRIX

    covered = (
        {r[3] for r in MATRIX}
        | {r[3] for r in DM05_MATRIX}
        | {
            "whatsapp.message.approve",
            "whatsapp.message.send",
            "mail.reply.approve",
            "mail.reply.send",
            "marketing.feedback.reply.approve",
        }
    )
    for cap in CATALOGUE.values():
        if cap.feature in FEATURES:
            assert cap.id in covered, cap.id


# ── deny by default ────────────────────────────────────────────────────────────


def test_unknown_capabilities_scopes_and_resource_kinds_are_denied() -> None:
    assert decide(EXECUTIVE, "dashboard.delete", res("dashboard", "sg")).reason == (
        "unknown_capability"
    )
    assert decide(MANAGER, "today.read", res("outlet_day", "nowhere")).reason == "unknown_scope"
    assert decide(MANAGER, "today.read", res("dashboard", "tampines")).reason == "wrong_resource"
    assert decide(employee("nobody"), "today.read", res("outlet_day", "tampines")).reason == (
        "no_grant"
    )


def test_inactive_revoked_expired_and_future_grants_are_denied() -> None:
    outlet = res("outlet_day", "tampines")
    assert decide(DISABLED, "today.read", outlet).reason == "subject_inactive"
    for grant in (
        Grant("today.read", "tampines", revoked=True),
        Grant("today.read", "tampines", valid_until=AT),
        Grant("today.read", "tampines", valid_from=AT + timedelta(seconds=1)),
        Grant("today.read", "tampines", purpose="marketing"),
    ):
        assert not decide(Subject("m", "employee", True, (grant,)), "today.read", outlet)


def test_a_grant_names_only_the_scope_kinds_its_capability_allows() -> None:
    # A mail grant over a whole brand is not a mailbox grant: mailboxes are named one by one.
    broad = employee("broad", ("mail.thread.read", "co"))
    assert decide(broad, "mail.thread.read", res("thread", "mb-buying")).reason == "no_grant"


def test_deferred_features_are_never_granted_but_their_restrictions_exist() -> None:
    hr = employee("hr", ("hr.payroll.read", "co"))
    kitchen = employee("kitchen", ("kitchen.production.read", "ck-1"))
    assert decide(hr, "hr.payroll.read", res("payroll", "le-1")).reason == "deferred_feature"
    assert decide(kitchen, "kitchen.production.read", res("kitchen_record", "ck-1")).reason == (
        "deferred_feature"
    )
    # Payroll stays a restricted field on employee records even before the feature exists.
    record = Resource("employee_record", "e-1", "co")
    assert POLICY.visible_fields(hr, record, ("name", "payroll"), at=AT) == ("name",)


# ── roles from the brief ───────────────────────────────────────────────────────


def test_managers_see_only_assigned_outlets() -> None:
    assert decide(MANAGER, "today.read", res("outlet_day", "tampines"))
    for other in ("jurong-east", "orchard"):
        assert decide(MANAGER, "today.read", res("outlet_day", other)).reason == "no_grant"


def test_executives_receive_only_explicitly_granted_aggregates() -> None:
    assert decide(EXECUTIVE, "today.aggregate.read", res("aggregate", "sg"))
    assert not decide(EXECUTIVE, "today.read", res("outlet_day", "tampines"))
    assert not decide(EXECUTIVE, "today.aggregate.read", res("aggregate", "b-beta"))


def test_finance_sees_assigned_entities_and_buyers_assigned_orders() -> None:
    assert decide(FINANCE, "finance.entity.read", res("ledger", "le-1"))
    assert not decide(FINANCE, "finance.entity.read", res("ledger", "le-2"))
    assert decide(BUYER, "purchasing.order.read", res("purchase_order", "tampines"))
    assert not decide(BUYER, "purchasing.order.read", res("purchase_order", "orchard"))


def test_identical_supplier_names_in_two_outlets_stay_separate() -> None:
    at_tampines = Resource("supplier_record", "s-1", "tampines", (), {"name": "Fresh Greens"})
    at_orchard = Resource("supplier_record", "s-2", "orchard", (), {"name": "Fresh Greens"})
    assert decide(BUYER, "purchasing.supplier.read", at_tampines)
    assert decide(BUYER, "purchasing.supplier.read", at_orchard).reason == "no_grant"
    # Bank details are a sensitive field: the buyer reads the record but not the field.
    assert decide(BUYER, "purchasing.supplier.read", at_tampines, fields=("bank_reference",)) == (
        Decision(False, "field_not_granted")
    )


def test_auditors_start_with_metadata_only() -> None:
    assert decide(AUDITOR, "audit.metadata.read", res("audit_event", "co"))
    assert decide(AUDITOR, "audit.content.read", res("audit_source", "co")).reason == "no_grant"
    assert not decide(AUDITOR, "today.read", res("outlet_day", "tampines"))


def test_it_administrators_configure_connections_without_reading_business_content() -> None:
    content = [c for c in CATALOGUE.values() if c.kind in {"read", "content"}]
    for cap in content:
        scope = "co" if "company" in cap.scopes else cap.scopes[0]
        target = {
            "business_account": "wa-alpha",
            "outlet": "tampines",
            "brand": "b-alpha",
            "market": "sg",
            "legal_entity": "le-1",
            "kitchen": "ck-1",
            "project": "pj-1",
        }.get(scope, "co")
        assert not decide(IT_ADMIN, cap.id, res(cap.resource, target)), cap.id


def test_read_access_alone_never_authorises_an_acting_capability() -> None:
    # Everyone's read, content and metadata capabilities, granted at the very top.
    reader = Subject(
        "reader",
        "employee",
        True,
        tuple(
            Grant(c.id, "co")
            for c in CATALOGUE.values()
            if c.kind not in ACTING_KINDS and "company" in c.scopes
        )
        + tuple(
            Grant(c.id, acc)
            for c in CATALOGUE.values()
            if c.kind not in ACTING_KINDS and "company" not in c.scopes
            for acc in ("mb-buying", "ig-alpha", "wa-alpha", "ck-1")
        ),
    )
    acting = [c for c in CATALOGUE.values() if is_acting(c.id)]
    assert acting
    for cap in acting:
        for target in ("tampines", "wa-alpha", "mb-buying", "ig-alpha", "sg", "co"):
            assert not decide(reader, cap.id, res(cap.resource, target)), (cap.id, target)


def test_service_identities_customers_and_suppliers_get_no_employee_rights() -> None:
    for outsider in (N8N, CUSTOMER, SUPPLIER):
        for cap in CATALOGUE.values():
            if cap.employee_only and not cap.deferred:
                decision = decide(outsider, cap.id, res(cap.resource, "co"))
                assert decision.reason == "not_an_employee", (outsider.id, cap.id)


# ── grant administration ───────────────────────────────────────────────────────


def test_grant_changes_are_scoped_and_never_self_serve() -> None:
    target = employee("new-manager")
    assert POLICY.may_change_grant(ACCESS_ADMIN, target, "today.read", "jurong-east", at=AT)
    assert (
        POLICY.may_change_grant(ACCESS_ADMIN, ACCESS_ADMIN, "today.read", "tampines", at=AT).reason
        == "self_change"
    )
    assert (
        POLICY.may_change_grant(ACCESS_ADMIN, target, "access.grants.manage", "sg", at=AT).reason
        == "admin_grant_needs_onboarding"
    )
    assert (
        POLICY.may_change_grant(ACCESS_ADMIN, target, "today.read", "co", at=AT).reason
        == "no_grant"
    )
    assert (
        POLICY.may_change_grant(ACCESS_ADMIN, N8N, "dashboard.view", "sg", at=AT).reason
        == "not_an_employee"
    )
    assert (
        POLICY.may_change_grant(MANAGER, target, "today.read", "tampines", at=AT).reason
        == "no_grant"
    )
    assert (
        POLICY.may_change_grant(ACCESS_ADMIN, target, "hr.payroll.read", "sg", at=AT).reason
        == "deferred_feature"
    )
    assert (
        POLICY.may_change_grant(ACCESS_ADMIN, target, "mail.thread.read", "sg", at=AT).reason
        == "wrong_scope_kind"
    )


# ── approvals: send, approve and edit ──────────────────────────────────────────


def draft(feature: str, scope: str, visibility: str = "private", **kw: object) -> Draft:
    base = {
        "id": "d-1",
        "author": "buyer",
        "feature": feature,
        "resource": Resource("message", "d-1", scope),
        "visibility": visibility,
        "destination": "thread-1",
        "recipients": ("contact-1",),
        "revision": 1,
        "payload": {"text": "synthetic reply"},
    }
    base.update(kw)
    return Draft(**base)  # type: ignore[arg-type]


def test_whatsapp_send_needs_a_valid_approval_from_someone_else() -> None:
    d = draft("whatsapp", "wa-alpha")
    assert ACTIONS.approve(BUYER, d, at=AT) == Decision(False, "self_approval")
    approval = ACTIONS.approve(PURCHASING_LEAD, d, at=AT)
    assert isinstance(approval, Approval)
    assert ACTIONS.may_dispatch(BUYER, PURCHASING_LEAD, d, None, at=AT).reason == "not_approved"
    assert ACTIONS.may_dispatch(BUYER, PURCHASING_LEAD, d, approval, at=AT)
    # Read access alone cannot send, even with a valid approval.
    reader = employee("reader", ("whatsapp.conversation.read", "wa-alpha"))
    assert ACTIONS.may_dispatch(reader, PURCHASING_LEAD, d, approval, at=AT).reason == "no_grant"


@pytest.mark.parametrize(
    "change",
    [
        {"payload": {"text": "edited after approval"}},
        {"destination": "thread-2"},
        {"recipients": ("contact-1", "contact-2")},
        {"revision": 2},
    ],
    ids=["content", "destination", "recipient", "revision"],
)
def test_editing_approved_content_destination_or_recipients_invalidates_approval(
    change: dict[str, object],
) -> None:
    d = draft("mail", "mb-buying")
    approval = ACTIONS.approve(PURCHASING_LEAD, d, at=AT)
    assert isinstance(approval, Approval)
    edited = replace(d, **change)  # type: ignore[arg-type]
    assert ACTIONS.may_dispatch(BUYER, PURCHASING_LEAD, edited, approval, at=AT).reason == (
        "approval_invalidated"
    )


def test_approvals_expire_and_are_rechecked_against_the_approvers_current_grants() -> None:
    d = draft("mail", "mb-buying")
    approval = ACTIONS.approve(PURCHASING_LEAD, d, at=AT)
    assert isinstance(approval, Approval)
    later = AT + timedelta(hours=49)
    assert ACTIONS.may_dispatch(BUYER, PURCHASING_LEAD, d, approval, at=later).reason == (
        "approval_expired"
    )
    demoted = replace(PURCHASING_LEAD, grants=())
    assert ACTIONS.may_dispatch(BUYER, demoted, d, approval, at=AT).reason == (
        "approver_no_longer_authorised"
    )
    assert ACTIONS.may_dispatch(BUYER, MARKETING_LEAD, d, approval, at=AT).reason == (
        "not_approved"
    )


def test_a_private_instagram_reply_never_becomes_public_through_a_shared_permission() -> None:
    private = replace(draft("instagram", "ig-alpha"), author="marketer-alpha")
    approval = ACTIONS.approve(MARKETING_LEAD, private, at=AT)
    assert isinstance(approval, Approval)
    assert ACTIONS.may_dispatch(MARKETER, MARKETING_LEAD, private, approval, at=AT)
    # Switching the approved private reply to public invalidates the approval…
    public = replace(private, visibility="public")
    assert ACTIONS.may_dispatch(MARKETING_LEAD, MARKETING_LEAD, public, approval, at=AT).reason == (
        "approval_invalidated"
    )
    # …and a fresh public approval still needs the publish capability, which DM send is not.
    public_approval = ACTIONS.approve(MARKETING_LEAD, public, at=AT)
    assert isinstance(public_approval, Approval)
    assert ACTIONS.may_dispatch(
        MARKETER, MARKETING_LEAD, public, public_approval, at=AT
    ).reason == ("no_grant")
    assert ACTIONS.may_dispatch(MARKETING_LEAD, MARKETING_LEAD, public, public_approval, at=AT)


def test_social_and_marketing_replies_are_public_and_need_publish_rights() -> None:
    social = replace(draft("social", "fb-tampines", "public"), author="manager-tampines")
    assert ACTIONS.may_dispatch(MANAGER, MARKETING_LEAD, social, None, at=AT).reason == (
        "not_approved"
    )
    assert (
        ACTIONS.may_dispatch(
            MANAGER, MARKETING_LEAD, replace(social, visibility="private"), None, at=AT
        ).reason
        == "visibility_not_supported"
    )
    marketing = replace(draft("marketing", "tampines", "public"), author="marketer-alpha")
    approval = ACTIONS.approve(MARKETING_LEAD, marketing, at=AT)
    assert isinstance(approval, Approval)
    assert ACTIONS.may_dispatch(MARKETER, MARKETING_LEAD, marketing, approval, at=AT).reason == (
        "no_grant"
    )
    assert ACTIONS.may_dispatch(MARKETING_LEAD, MARKETING_LEAD, marketing, approval, at=AT)


# ── AI dashboards: every widget, source and recipient re-evaluated ─────────────

SALES = Widget("sales", "today.read", "tampines", (("today.read", "tampines"),))
SALES_JE = Widget("sales-je", "today.read", "jurong-east")
MARGIN = Widget("margin", "marketing.campaign.analytics.view", "b-alpha", (), ("margin",))
BOARD = Dashboard("db-1", "executive", "tampines", (SALES, SALES_JE, MARGIN))


def test_dashboard_widgets_are_rechecked_per_viewer() -> None:
    viewer = employee("viewer", ("dashboard.view", "tampines"), ("today.read", "tampines"))
    assert DASHBOARDS.visible_widgets(viewer, BOARD, at=AT) == (SALES,)
    assert DASHBOARDS.visible_widgets(MANAGER, BOARD, at=AT) == (SALES,)
    assert DASHBOARDS.visible_widgets(AREA_MANAGER, BOARD, at=AT) == ()  # no dashboard.view


def test_sharing_cannot_expand_a_recipients_grants() -> None:
    owner = employee(
        "owner",
        ("dashboard.share", "tampines"),
        ("dashboard.view", "tampines"),
        ("today.read", "tampines"),
        ("today.read", "jurong-east"),
    )
    recipient = employee("recipient", ("dashboard.view", "tampines"), ("today.read", "tampines"))
    shared = DASHBOARDS.share(owner, BOARD, [recipient], at=AT)
    assert shared == {"recipient": (SALES,)}
    assert DASHBOARDS.visible_widgets(owner, BOARD, at=AT) == (SALES, SALES_JE)
    assert DASHBOARDS.share(MANAGER, BOARD, [recipient], at=AT) == Decision(False, "no_grant")


def test_export_needs_every_widget_and_view_alone_cannot_export() -> None:
    exporter = employee("exporter", ("dashboard.export", "tampines"), ("today.read", "tampines"))
    assert DASHBOARDS.export(exporter, BOARD, at=AT).reason == "widget_not_granted"
    assert DASHBOARDS.export(MANAGER, BOARD, at=AT).reason == "no_grant"
    small = replace(BOARD, widgets=(SALES,))
    assert DASHBOARDS.export(exporter, small, at=AT)


def test_scheduled_delivery_rechecks_scheduler_and_recipients_at_delivery() -> None:
    scheduler = employee("scheduler", ("dashboard.schedule", "tampines"))
    recipient = employee("r", ("dashboard.view", "tampines"), ("today.read", "tampines"))
    assert DASHBOARDS.deliver_scheduled(scheduler, BOARD, [recipient], at=AT) == {"r": (SALES,)}
    # Between scheduling and delivery the recipient lost Tampines: nothing is delivered.
    revoked = replace(
        recipient,
        grants=(Grant("dashboard.view", "tampines"), Grant("today.read", "tampines", revoked=True)),
    )
    assert DASHBOARDS.deliver_scheduled(scheduler, BOARD, [revoked], at=AT) == {}
    gone = replace(scheduler, active=False)
    assert DASHBOARDS.deliver_scheduled(gone, BOARD, [recipient], at=AT) == {}
    assert DASHBOARDS.deliver_scheduled(scheduler, BOARD, [N8N], at=AT) == {}


def test_a_widgets_evidence_source_is_rechecked() -> None:
    sourced = Widget("w", "today.read", "tampines", (("purchasing.supplier.read", "tampines"),))
    board = replace(BOARD, widgets=(sourced,))
    viewer = employee("v", ("dashboard.view", "tampines"), ("today.read", "tampines"))
    assert DASHBOARDS.visible_widgets(viewer, board, at=AT) == ()
    assert DASHBOARDS.visible_widgets(MANAGER, board, at=AT) == (sourced,)
