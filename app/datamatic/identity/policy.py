"""One server-side policy service. Deny by default.

Every decision takes the subject as the server resolved it (never a role or scope
the client sent), the action, the resource with its position in the hierarchy,
the purpose, the requested fields and the time. It allows only when an active
employee holds a valid, unrevoked grant of exactly that capability over a node
that covers the resource. Anything else, including an unknown capability, a
deferred one, a disabled employee, a service identity asking for employee rights
or a missing field grant, is a denial with a reason code.

This module is pure: it touches no database and no network. Endpoints that serve
scoped rows are additionally enforced by PostgreSQL row-level security (migration
0002), which resolves the employee from the session itself. Modules without
endpoints yet (connectors, marketing screens, dashboards) are covered by executable
policy tests against synthetic resources; nothing here claims they are integrated.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from app.datamatic.identity.capabilities import ACTING_KINDS, CATALOGUE

SubjectKind = Literal["employee", "service", "customer", "supplier"]

#: How long an approval stays valid at most (proposed in the business register).
APPROVAL_MAX_AGE = timedelta(hours=48)


# ── the hierarchy ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Node:
    id: str
    kind: str
    parents: tuple[str, ...] = ()


@dataclass(frozen=True)
class Hierarchy:
    """Company, markets, brands, legal entities, outlets, kitchens, projects, accounts.

    A node may have several parents (an outlet belongs to a brand and to a legal
    entity). A grant over a node covers every node below it.
    """

    nodes: Mapping[str, Node]

    @classmethod
    def of(cls, nodes: Iterable[Node]) -> Hierarchy:
        table = {n.id: n for n in nodes}
        for node in table.values():
            for parent in node.parents:
                if parent not in table:
                    raise ValueError(f"unknown parent {parent}")
        return cls(table)

    def covers(self, ancestor: str, node: str) -> bool:
        seen: set[str] = set()
        stack = [node]
        while stack:
            current = stack.pop()
            if current == ancestor:
                return True
            if current in seen or current not in self.nodes:
                continue
            seen.add(current)
            stack.extend(self.nodes[current].parents)
        return False

    def kind(self, node: str) -> str | None:
        found = self.nodes.get(node)
        return found.kind if found else None


# ── subjects, grants, resources ────────────────────────────────────────────────


@dataclass(frozen=True)
class Grant:
    capability: str
    scope: str
    purpose: str = "operations"
    valid_from: datetime = datetime(2000, 1, 1, tzinfo=UTC)
    valid_until: datetime | None = None
    revoked: bool = False

    def live(self, at: datetime) -> bool:
        if self.revoked or at < self.valid_from:
            return False
        return self.valid_until is None or at < self.valid_until


@dataclass(frozen=True)
class Subject:
    """Who is asking, as the server resolved them from a validated session."""

    id: str
    kind: SubjectKind
    active: bool
    grants: tuple[Grant, ...] = ()


@dataclass(frozen=True)
class Resource:
    kind: str
    id: str
    #: The node the resource lives under (an outlet, a mailbox, a professional account…).
    scope: str
    #: Further nodes that must also be covered (an outlet's thread in one mailbox).
    also: tuple[str, ...] = ()
    attributes: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str

    def __bool__(self) -> bool:
        return self.allowed


ALLOW = Decision(True, "allowed")


def deny(reason: str) -> Decision:
    return Decision(False, reason)


#: Fields that need a separate capability, by resource kind.
SENSITIVE_FIELDS: Mapping[str, Mapping[str, str]] = {
    "conversation": {
        "customer_phone": "whatsapp.customer_details.read",
        "customer_name": "whatsapp.customer_details.read",
    },
    "campaign": {"cost": "marketing.costs.view", "margin": "finance.margin.view"},
    "campaign_analytics": {"cost": "marketing.costs.view", "margin": "finance.margin.view"},
    "supplier_record": {"bank_reference": "purchasing.sensitive.read"},
    "employee_record": {"payroll": "hr.payroll.read"},
}


class PolicyService:
    def __init__(self, hierarchy: Hierarchy) -> None:
        self.hierarchy = hierarchy

    # The single decision point.
    def decide(
        self,
        subject: Subject,
        action: str,
        resource: Resource,
        *,
        at: datetime,
        purpose: str = "operations",
        fields: Sequence[str] = (),
    ) -> Decision:
        cap = CATALOGUE.get(action)
        if cap is None:
            return deny("unknown_capability")
        if cap.deferred:
            return deny("deferred_feature")
        if not subject.active:
            return deny("subject_inactive")
        if cap.employee_only and subject.kind != "employee":
            return deny("not_an_employee")
        if not cap.employee_only and subject.kind != "service":
            return deny("service_only")
        if cap.resource != resource.kind:
            return deny("wrong_resource")
        if self.hierarchy.kind(resource.scope) is None:
            return deny("unknown_scope")
        for node in (resource.scope, *resource.also):
            if not self._granted(subject, action, node, at=at, purpose=purpose):
                return deny("no_grant")
        sensitive = SENSITIVE_FIELDS.get(resource.kind, {})
        for name in fields:
            needed = sensitive.get(name)
            if needed is None:
                continue
            if not self._granted(subject, needed, resource.scope, at=at, purpose=purpose):
                return deny("field_not_granted")
        return ALLOW

    def visible_fields(
        self, subject: Subject, resource: Resource, fields: Sequence[str], *, at: datetime
    ) -> tuple[str, ...]:
        """The requested fields this subject may see; sensitive ones need their own grant."""
        sensitive = SENSITIVE_FIELDS.get(resource.kind, {})
        return tuple(
            f
            for f in fields
            if f not in sensitive or self._granted(subject, sensitive[f], resource.scope, at=at)
        )

    def _granted(
        self,
        subject: Subject,
        capability: str,
        node: str,
        *,
        at: datetime,
        purpose: str = "operations",
    ) -> bool:
        cap = CATALOGUE.get(capability)
        if cap is None or cap.deferred:
            return False
        for grant in subject.grants:
            if grant.capability != capability or not grant.live(at):
                continue
            if grant.purpose != purpose:
                continue
            if self.hierarchy.kind(grant.scope) not in cap.scopes:
                continue
            if self.hierarchy.covers(grant.scope, node):
                return True
        return False

    # ── grant administration: separate from reading, never self-serve ─────────
    def may_change_grant(
        self, actor: Subject, target: Subject, capability: str, scope: str, *, at: datetime
    ) -> Decision:
        if not actor.active or actor.kind != "employee":
            return deny("subject_inactive")
        if actor.id == target.id:
            return deny("self_change")
        cap = CATALOGUE.get(capability)
        if cap is None:
            return deny("unknown_capability")
        if cap.deferred:
            return deny("deferred_feature")
        if capability.startswith("access."):
            return deny("admin_grant_needs_onboarding")
        if cap.employee_only and target.kind != "employee":
            return deny("not_an_employee")
        if self.hierarchy.kind(scope) not in cap.scopes:
            return deny("wrong_scope_kind")
        if not self._granted(actor, "access.grants.manage", scope, at=at):
            return deny("no_grant")
        return ALLOW


# ── approvals: bound to exact content, destination, recipients and revision ────


def content_digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class Draft:
    id: str
    author: str
    feature: str
    resource: Resource
    #: ``private`` (DM, email, WhatsApp) or ``public`` (comment, review reply, publication).
    visibility: Literal["private", "public"]
    destination: str
    recipients: tuple[str, ...]
    revision: int
    payload: Mapping[str, Any]

    @property
    def digest(self) -> str:
        return content_digest(
            {
                "payload": dict(self.payload),
                "destination": self.destination,
                "recipients": list(self.recipients),
                "revision": self.revision,
                "visibility": self.visibility,
            }
        )


@dataclass(frozen=True)
class Approval:
    draft_id: str
    digest: str
    approver: str
    approved_at: datetime
    expires_at: datetime


#: For each feature: which capability drafts, approves and sends (by visibility).
DISPATCH: Mapping[str, Mapping[str, str]] = {
    "whatsapp": {"approve": "whatsapp.message.approve", "private": "whatsapp.message.send"},
    "mail": {"approve": "mail.reply.approve", "private": "mail.reply.send"},
    "instagram": {
        "approve": "instagram.reply.approve",
        "private": "instagram.dm.send",
        "public": "instagram.comment.publish",
    },
    "social": {"approve": "marketing.feedback.reply.approve", "public": "social.reply.send"},
    "marketing": {
        "approve": "marketing.feedback.reply.approve",
        "public": "marketing.feedback.reply.publish",
    },
}


class ActionPolicy:
    """Approve and dispatch: the approval holds only for exactly what was approved."""

    def __init__(self, policy: PolicyService) -> None:
        self.policy = policy

    def approve(self, approver: Subject, draft: Draft, *, at: datetime) -> Approval | Decision:
        rules = DISPATCH.get(draft.feature)
        if rules is None:
            return deny("unknown_feature")
        if approver.id == draft.author:
            return deny("self_approval")
        decision = self.policy.decide(
            approver, rules["approve"], _as(draft.resource, rules["approve"]), at=at
        )
        if not decision:
            return decision
        return Approval(draft.id, draft.digest, approver.id, at, at + APPROVAL_MAX_AGE)

    def may_dispatch(
        self,
        sender: Subject,
        approver: Subject,
        draft: Draft,
        approval: Approval | None,
        *,
        at: datetime,
    ) -> Decision:
        rules = DISPATCH.get(draft.feature)
        if rules is None:
            return deny("unknown_feature")
        send_capability = rules.get(draft.visibility)
        if send_capability is None:
            return deny("visibility_not_supported")
        if approval is None or approval.draft_id != draft.id:
            return deny("not_approved")
        if approval.digest != draft.digest:
            # An edit to the content, the destination, a recipient, the revision or the
            # visibility after approval invalidates it.
            return deny("approval_invalidated")
        if at >= approval.expires_at:
            return deny("approval_expired")
        if approval.approver != approver.id:
            return deny("not_approved")
        # Recheck the approver's authority now, not when they approved.
        recheck = self.policy.decide(
            approver, rules["approve"], _as(draft.resource, rules["approve"]), at=at
        )
        if not recheck:
            return deny("approver_no_longer_authorised")
        return self.policy.decide(
            sender, send_capability, _as(draft.resource, send_capability), at=at
        )


def _as(resource: Resource, capability_id: str) -> Resource:
    """The same resource, typed for the capability being checked."""
    cap = CATALOGUE[capability_id]
    return Resource(cap.resource, resource.id, resource.scope, resource.also, resource.attributes)


# ── dashboards: every widget, metric, source and recipient re-evaluated ────────


@dataclass(frozen=True)
class Widget:
    id: str
    #: The capability that reading the widget's metric needs, and where.
    metric_capability: str
    scope: str
    #: Sources the widget's evidence comes from: each is rechecked.
    evidence: tuple[tuple[str, str], ...] = ()
    fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class Dashboard:
    id: str
    owner: str
    scope: str
    widgets: tuple[Widget, ...]


class DashboardPolicy:
    def __init__(self, policy: PolicyService) -> None:
        self.policy = policy

    def _dash(self, dashboard: Dashboard) -> Resource:
        return Resource("dashboard", dashboard.id, dashboard.scope)

    def may(self, subject: Subject, action: str, dashboard: Dashboard, *, at: datetime) -> Decision:
        if not action.startswith("dashboard."):
            return deny("unknown_capability")
        return self.policy.decide(subject, action, self._dash(dashboard), at=at)

    def visible_widgets(
        self, viewer: Subject, dashboard: Dashboard, *, at: datetime
    ) -> tuple[Widget, ...]:
        """What this viewer may see *now*: sharing never widens a viewer's grants."""
        if not self.may(viewer, "dashboard.view", dashboard, at=at):
            return ()
        shown = []
        for widget in dashboard.widgets:
            if not self._widget_ok(viewer, widget, at=at):
                continue
            shown.append(widget)
        return tuple(shown)

    def _widget_ok(self, subject: Subject, widget: Widget, *, at: datetime) -> bool:
        cap = CATALOGUE.get(widget.metric_capability)
        if cap is None:
            return False
        metric = Resource(cap.resource, widget.id, widget.scope)
        if not self.policy.decide(
            subject, widget.metric_capability, metric, at=at, fields=widget.fields
        ):
            return False
        for evidence_capability, evidence_scope in widget.evidence:
            ecap = CATALOGUE.get(evidence_capability)
            if ecap is None:
                return False
            source = Resource(ecap.resource, widget.id, evidence_scope)
            if not self.policy.decide(subject, evidence_capability, source, at=at):
                return False
        return True

    def export(self, subject: Subject, dashboard: Dashboard, *, at: datetime) -> Decision:
        allowed = self.may(subject, "dashboard.export", dashboard, at=at)
        if not allowed:
            return allowed
        if any(not self._widget_ok(subject, w, at=at) for w in dashboard.widgets):
            # An export carries everything in it; partial visibility is not enough.
            return deny("widget_not_granted")
        return ALLOW

    def share(
        self,
        sharer: Subject,
        dashboard: Dashboard,
        recipients: Sequence[Subject],
        *,
        at: datetime,
    ) -> Mapping[str, tuple[Widget, ...]] | Decision:
        allowed = self.may(sharer, "dashboard.share", dashboard, at=at)
        if not allowed:
            return allowed
        # Each recipient sees only what their own grants allow; nothing is copied to them.
        return {r.id: self.visible_widgets(r, dashboard, at=at) for r in recipients}

    def deliver_scheduled(
        self,
        scheduler: Subject,
        dashboard: Dashboard,
        recipients: Sequence[Subject],
        *,
        at: datetime,
    ) -> Mapping[str, tuple[Widget, ...]]:
        """At delivery time: the scheduler's right and every recipient's grants, rechecked."""
        if not self.may(scheduler, "dashboard.schedule", dashboard, at=at):
            return {}
        out: dict[str, tuple[Widget, ...]] = {}
        for recipient in recipients:
            widgets = self.visible_widgets(recipient, dashboard, at=at)
            if widgets:
                out[recipient.id] = widgets
        return out


def is_acting(capability_id: str) -> bool:
    cap = CATALOGUE.get(capability_id)
    return cap is not None and cap.kind in ACTING_KINDS
