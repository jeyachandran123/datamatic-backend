"""Stable capability identifiers for Release 1 (DM-04).

A capability names one action on one kind of resource. It is granted to one
employee over one scope node (company, market, brand, legal entity, outlet,
kitchen, project or connected business account) and covers that node and
everything below it. Identifiers are stable: later phases add new ones and never
change the meaning of an existing one.

Kinds keep reading apart from acting. A ``read``, ``content`` or ``metadata``
capability never authorises a ``draft``, ``approve``, ``dispatch``, ``export`` or
``admin`` action, and connection management (``admin``) carries no access to the
business content that flows through the connection.

Every feature below is mandatory for Release 1 except HR/payroll intelligence and
central-kitchen intelligence, which are deferred. Their scopes (kitchen nodes)
and their sensitive-field restrictions exist now, so nothing has to be loosened
when they arrive.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

Kind = Literal[
    "read", "content", "metadata", "draft", "approve", "dispatch", "export", "admin", "manage"
]
Feature = Literal[
    "core",
    "access",
    "audit",
    "whatsapp",
    "mail",
    "instagram",
    "social",
    "marketing",
    "dashboard",
    "onboarding",
    "workflow",
    "deferred",
]
ScopeKind = Literal[
    "company", "market", "brand", "legal_entity", "outlet", "kitchen", "project", "business_account"
]

#: Actions that act on the world or on access. Only their own capability authorises them.
ACTING_KINDS: frozenset[str] = frozenset(
    {"draft", "approve", "dispatch", "export", "admin", "manage"}
)


@dataclass(frozen=True)
class Capability:
    id: str
    feature: Feature
    kind: Kind
    #: The kind of resource the capability applies to.
    resource: str
    #: Scope kinds a grant of this capability may name.
    scopes: tuple[ScopeKind, ...]
    #: True: only for employees (never a service identity, customer or supplier).
    employee_only: bool = True
    #: Deferred in Release 1: defined so nothing is loosened later, never granted now.
    deferred: bool = False


_ORG: tuple[ScopeKind, ...] = ("company", "market", "brand", "outlet")
_ACCOUNT: tuple[ScopeKind, ...] = ("company", "brand", "business_account")


def _caps(*items: Capability) -> dict[str, Capability]:
    out: dict[str, Capability] = {}
    for item in items:
        if item.id in out:
            raise ValueError(f"duplicate capability {item.id}")
        out[item.id] = item
    return out


CATALOGUE: Mapping[str, Capability] = _caps(
    # ── core business reading ──────────────────────────────────────────────────
    Capability("today.read", "core", "read", "outlet_day", _ORG),
    Capability("today.aggregate.read", "core", "read", "aggregate", ("company", "market", "brand")),
    Capability(
        "purchasing.order.read",
        "core",
        "read",
        "purchase_order",
        ("company", "outlet", "kitchen", "project"),
    ),
    Capability(
        "purchasing.supplier.read",
        "core",
        "read",
        "supplier_record",
        ("company", "outlet", "kitchen", "project"),
    ),
    Capability(
        "purchasing.sensitive.read",
        "core",
        "content",
        "supplier_sensitive",
        ("company", "outlet", "kitchen", "project"),
    ),
    Capability("finance.entity.read", "core", "read", "ledger", ("company", "legal_entity")),
    Capability(
        "finance.margin.view",
        "core",
        "content",
        "margin",
        ("company", "market", "brand", "legal_entity"),
    ),
    # ── administering access and auditing ──────────────────────────────────────
    Capability(
        "access.grants.manage", "access", "admin", "grant", ("company", "market", "brand", "outlet")
    ),
    Capability("access.employees.manage", "access", "admin", "employee", ("company",)),
    # DM-05: granting and removing administrators is its own right, held at company scope.
    Capability("access.administrators.manage", "access", "admin", "administrator", ("company",)),
    Capability("audit.metadata.read", "audit", "metadata", "audit_event", ("company",)),
    # ── DM-05 onboarding: organisation, ownership and source mappings ─────────
    Capability(
        "organisation.manage",
        "onboarding",
        "admin",
        "organisation",
        ("company", "market", "brand"),
    ),
    Capability("mapping.review", "onboarding", "manage", "mapping", _ORG),
    Capability("mapping.metadata.read", "onboarding", "metadata", "mapping", _ORG),
    #: Amounts behind a mapping's coverage are business figures, not mapping metadata.
    Capability(
        "mapping.reconcile.view",
        "onboarding",
        "content",
        "reconciliation",
        ("company", "legal_entity"),
    ),
    Capability("audit.content.read", "audit", "content", "audit_source", ("company",)),
    # ── 1. WhatsApp Business ───────────────────────────────────────────────────
    Capability("whatsapp.connection.manage", "whatsapp", "manage", "connection", _ACCOUNT),
    Capability("whatsapp.conversation.read", "whatsapp", "content", "conversation", _ACCOUNT),
    Capability(
        "whatsapp.customer_details.read", "whatsapp", "content", "customer_details", _ACCOUNT
    ),
    Capability("whatsapp.attachment.read", "whatsapp", "content", "attachment", _ACCOUNT),
    Capability("whatsapp.message.draft", "whatsapp", "draft", "message", _ACCOUNT),
    Capability("whatsapp.message.approve", "whatsapp", "approve", "message", _ACCOUNT),
    Capability("whatsapp.message.send", "whatsapp", "dispatch", "message", _ACCOUNT),
    # ── 2. Gmail and Microsoft 365 Outlook ─────────────────────────────────────
    Capability("mail.mailbox.manage", "mail", "manage", "mailbox", ("company", "business_account")),
    Capability("mail.thread.read", "mail", "content", "thread", ("business_account",)),
    Capability("mail.attachment.read", "mail", "content", "attachment", ("business_account",)),
    Capability(
        "mail.invoice_intake.submit", "mail", "draft", "invoice_intake", ("business_account",)
    ),
    Capability("mail.reply.draft", "mail", "draft", "reply", ("business_account",)),
    Capability("mail.reply.approve", "mail", "approve", "reply", ("business_account",)),
    Capability("mail.reply.send", "mail", "dispatch", "reply", ("business_account",)),
    # ── 3. Instagram (professional accounts) ───────────────────────────────────
    Capability("instagram.account.manage", "instagram", "manage", "account", _ACCOUNT),
    Capability("instagram.dm.read", "instagram", "content", "direct_message", _ACCOUNT),
    Capability("instagram.comment.read", "instagram", "content", "comment", _ACCOUNT),
    Capability("instagram.mention.read", "instagram", "content", "mention", _ACCOUNT),
    Capability("instagram.reply.draft", "instagram", "draft", "reply", _ACCOUNT),
    Capability("instagram.reply.approve", "instagram", "approve", "reply", _ACCOUNT),
    Capability("instagram.dm.send", "instagram", "dispatch", "private_reply", _ACCOUNT),
    Capability("instagram.comment.publish", "instagram", "dispatch", "public_reply", _ACCOUNT),
    # ── 4. Social monitoring (Instagram, Facebook Pages, Google Business reviews) ─
    Capability(
        "social.item.view", "social", "content", "social_item", _ORG + ("business_account",)
    ),
    Capability(
        "social.item.assign", "social", "manage", "social_item", _ORG + ("business_account",)
    ),
    Capability(
        "social.item.escalate", "social", "manage", "social_item", _ORG + ("business_account",)
    ),
    Capability(
        "social.item.resolve", "social", "manage", "social_item", _ORG + ("business_account",)
    ),
    Capability(
        "social.reply.send", "social", "dispatch", "social_reply", _ORG + ("business_account",)
    ),
    # DM-05: administering Facebook Page and Google Business Profile connections. Like the
    # other connection rights it carries no access to the content they bring in.
    Capability("social.source.manage", "social", "manage", "connection", _ACCOUNT),
    # ── 5. Marketing (MKT-01 to MKT-04) ────────────────────────────────────────
    Capability("marketing.feedback.view", "marketing", "content", "feedback", _ORG),
    Capability("marketing.feedback.reply.draft", "marketing", "draft", "feedback_reply", _ORG),
    Capability("marketing.feedback.reply.approve", "marketing", "approve", "feedback_reply", _ORG),
    Capability("marketing.feedback.reply.publish", "marketing", "dispatch", "feedback_reply", _ORG),
    Capability("marketing.publication.verify", "marketing", "read", "publication", _ORG),
    Capability("marketing.campaign.manage", "marketing", "manage", "campaign", _ORG),
    Capability(
        "marketing.campaign.analytics.view", "marketing", "read", "campaign_analytics", _ORG
    ),
    Capability("marketing.costs.view", "marketing", "content", "campaign_costs", _ORG),
    Capability("marketing.menu_discrepancy.view", "marketing", "read", "menu_discrepancy", _ORG),
    Capability(
        "marketing.menu_discrepancy.resolve", "marketing", "manage", "menu_discrepancy", _ORG
    ),
    Capability("marketing.launch.manage", "marketing", "manage", "launch", _ORG),
    Capability("marketing.launch.acknowledge", "marketing", "draft", "launch_task", _ORG),
    # ── 6. AI dashboards ───────────────────────────────────────────────────────
    Capability("dashboard.generate", "dashboard", "draft", "dashboard", _ORG),
    Capability("dashboard.view", "dashboard", "read", "dashboard", _ORG),
    Capability("dashboard.create", "dashboard", "draft", "dashboard", _ORG),
    Capability("dashboard.edit", "dashboard", "draft", "dashboard", _ORG),
    Capability("dashboard.save", "dashboard", "draft", "dashboard", _ORG),
    Capability("dashboard.drilldown", "dashboard", "read", "dashboard", _ORG),
    Capability("dashboard.share", "dashboard", "manage", "dashboard", _ORG),
    Capability("dashboard.export", "dashboard", "export", "dashboard", _ORG),
    Capability("dashboard.schedule", "dashboard", "manage", "dashboard", _ORG),
    # ── DM-05A workflow operations: watching and replaying are two rights. Neither shows
    #    message content, contacts or order numbers, and neither manages a connection.
    Capability("workflow.health.view", "workflow", "metadata", "workflow", _ORG),
    Capability("workflow.job.replay", "workflow", "manage", "workflow_job", _ORG),
    # ── deferred features: scopes and restrictions exist, never granted in R1 ──
    Capability(
        "hr.payroll.read",
        "deferred",
        "content",
        "payroll",
        ("company", "legal_entity"),
        deferred=True,
    ),
    Capability(
        "kitchen.production.read", "deferred", "read", "kitchen_record", ("kitchen",), deferred=True
    ),
    # ── service identities (n8n): transport only, never employee reporting ────
    Capability(
        "connector.job.run",
        "core",
        "dispatch",
        "connector_job",
        ("business_account",),
        employee_only=False,
    ),
)

#: The six Release 1 features this phase builds authorisation rules for.
FEATURES: tuple[Feature, ...] = (
    "whatsapp",
    "mail",
    "instagram",
    "social",
    "marketing",
    "dashboard",
)


def capability(identifier: str) -> Capability | None:
    return CATALOGUE.get(identifier)
