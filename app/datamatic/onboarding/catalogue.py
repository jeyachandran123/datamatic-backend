"""Fixed vocabularies for onboarding: role templates, providers and their operations.

Role templates are bundles of catalogued capabilities assigned together at one scope. They
are a convenience for administrators, never a new kind of authority: each becomes ordinary
grants, and the database decides who may grant what. Nothing here names a pilot outlet, a
company or a person.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from app.datamatic.identity.capabilities import CATALOGUE


@dataclass(frozen=True)
class RoleTemplate:
    key: str
    title: str
    description: str
    capabilities: tuple[str, ...]
    scope_kinds: tuple[str, ...]


ROLES: Mapping[str, RoleTemplate] = {
    r.key: r
    for r in (
        RoleTemplate(
            "administrator",
            "Administrator",
            "People, access, organisation and mapping review. No business figures, messages "
            "or financial records.",
            (
                "access.administrators.manage",
                "access.employees.manage",
                "access.grants.manage",
                "organisation.manage",
                "mapping.review",
                "audit.metadata.read",
            ),
            ("company",),
        ),
        RoleTemplate(
            "delegated_administrator",
            "Delegated administrator",
            "Grants and organisation records inside one market or brand. Cannot create "
            "administrators.",
            ("access.grants.manage", "organisation.manage"),
            ("market", "brand"),
        ),
        RoleTemplate(
            "it_administrator",
            "IT administrator",
            "Maintains WhatsApp, mailbox, Instagram, Facebook Page and Google Business "
            "Profile connections. No access to their messages or to financial records.",
            (
                "whatsapp.connection.manage",
                "mail.mailbox.manage",
                "instagram.account.manage",
                "social.source.manage",
            ),
            ("company",),
        ),
        RoleTemplate(
            "data_steward",
            "Data steward",
            "Reviews and confirms source mappings. Sees mapping metadata only, never amounts.",
            ("mapping.review", "mapping.metadata.read"),
            ("company", "market", "brand"),
        ),
        RoleTemplate(
            "finance_reviewer",
            "Finance reviewer",
            "Sees the amounts behind mapping coverage in the reconciliation preview.",
            ("mapping.reconcile.view",),
            ("company",),
        ),
        RoleTemplate(
            "outlet_manager",
            "Outlet manager",
            "Today and supplier records for one outlet.",
            ("today.read", "purchasing.supplier.read"),
            ("outlet",),
        ),
        RoleTemplate(
            "area_manager",
            "Area manager",
            "Today for every outlet in the chosen market, brand or outlet.",
            ("today.read",),
            ("market", "brand", "outlet"),
        ),
        RoleTemplate(
            "workflow_observer",
            "Workflow observer",
            "Sees whether workflows run, what is waiting and what needs attention. Cannot "
            "replay anything and sees no message content.",
            ("workflow.health.view",),
            ("company", "market", "brand", "outlet"),
        ),
        RoleTemplate(
            "workflow_operator",
            "Workflow operator",
            "Everything an observer sees, and may replay a job that certainly had no effect. "
            "Cannot approve, change or send anything new.",
            ("workflow.health.view", "workflow.job.replay"),
            ("company", "market", "brand", "outlet"),
        ),
    )
}


def _check_roles() -> None:
    for role in ROLES.values():
        for capability in role.capabilities:
            cap = CATALOGUE.get(capability)
            if cap is None or cap.deferred or not cap.employee_only:
                raise ValueError(f"{role.key}: {capability} cannot be in a role template")
            for kind in role.scope_kinds:
                if kind not in cap.scopes:
                    raise ValueError(f"{role.key}: {capability} cannot be granted at {kind}")


_check_roles()

PROVIDERS: Mapping[str, str] = {
    "whatsapp": "WhatsApp Business",
    "gmail": "Gmail",
    "outlook": "Microsoft 365 Outlook",
    "instagram": "Instagram professional account",
    "facebook_page": "Facebook Page",
    "google_business_profile": "Google Business Profile location",
}

#: The capability that administers each provider's connections (mirrors the database).
PROVIDER_CAPABILITY: Mapping[str, str] = {
    "whatsapp": "whatsapp.connection.manage",
    "gmail": "mail.mailbox.manage",
    "outlook": "mail.mailbox.manage",
    "instagram": "instagram.account.manage",
    "facebook_page": "social.source.manage",
    "google_business_profile": "social.source.manage",
}

#: Operations a connection may later be allowed to perform (mirrors the database).
OPERATIONS: Mapping[str, tuple[str, ...]] = {
    "whatsapp": (
        "receive_message",
        "receive_attachment",
        "send_approved_template",
        "send_approved_reply",
        "delivery_status",
    ),
    "gmail": ("read_thread", "read_attachment", "send_approved_reply"),
    "outlook": ("read_thread", "read_attachment", "send_approved_reply"),
    "instagram": (
        "read_direct_message",
        "read_comment",
        "read_mention",
        "send_approved_private_reply",
        "publish_approved_comment_reply",
    ),
    "facebook_page": ("read_comment", "read_recommendation", "publish_approved_comment_reply"),
    "google_business_profile": ("read_review", "publish_approved_review_reply"),
}

OPERATION_LABELS: Mapping[str, str] = {
    "receive_message": "Receive messages",
    "receive_attachment": "Receive attachments",
    "send_approved_template": "Send approved templates",
    "send_approved_reply": "Send approved replies",
    "delivery_status": "Delivery status",
    "read_thread": "Read threads",
    "read_attachment": "Read attachments",
    "read_direct_message": "Read direct messages",
    "read_comment": "Read comments",
    "read_mention": "Read mentions",
    "send_approved_private_reply": "Send approved private replies",
    "publish_approved_comment_reply": "Publish approved comment replies",
    "read_recommendation": "Read recommendations",
    "read_review": "Read reviews",
    "publish_approved_review_reply": "Publish approved review replies",
}

#: Why no live operation can run yet: provider adapters arrive in later phases.
LIVE_UNAVAILABLE: Mapping[str, str] = {
    "whatsapp": "Live WhatsApp operations arrive with the provider adapter in DM-05B.",
    "gmail": "Live Gmail operations arrive with the provider adapter in DM-05B.",
    "outlook": "Live Outlook operations arrive with the provider adapter in DM-05B.",
    "instagram": "Live Instagram operations arrive with the provider adapter in DM-05C.",
    "facebook_page": "Live Facebook Page operations arrive with the provider adapter in DM-05C.",
    "google_business_profile": (
        "Live Google Business Profile operations arrive with the provider adapter in DM-05C."
    ),
}

#: Capabilities that make the Setup area relevant to someone.
SETUP_CAPABILITIES: frozenset[str] = frozenset(
    {
        "access.administrators.manage",
        "access.employees.manage",
        "access.grants.manage",
        "organisation.manage",
        "mapping.review",
        "mapping.metadata.read",
        "mapping.reconcile.view",
        *PROVIDER_CAPABILITY.values(),
    }
)
