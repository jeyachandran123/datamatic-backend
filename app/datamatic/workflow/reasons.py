"""Every reason code a person may meet in Workflow health, in plain words.

The database decides and answers with a code; this is the one place that explains it. An
explanation says what is true and who can change it. It never names an account, a person, an
address or a message, and never suggests sending again when the outcome is in doubt.
"""

from __future__ import annotations

from collections.abc import Mapping

REASONS: Mapping[str, tuple[str, str]] = {
    # ── the approval or the event it answers ───────────────────────────────────
    "approval_pending": ("Not approved", "Nobody has approved this message yet."),
    "approval_revoked": ("Approval withdrawn", "The approval was withdrawn before sending."),
    "approval_expired": (
        "Approval expired",
        "The approval ran out before the message could be sent. It needs a new approval.",
    ),
    "approval_invalid": (
        "Approval not accepted",
        "This approval did not come from an authorised person.",
    ),
    "payload_changed": (
        "Message changed",
        "The message is no longer the one that was approved. It needs a new approval.",
    ),
    "recipient_changed": (
        "Recipient changed",
        "The recipient is no longer the one that was approved.",
    ),
    "event_revised": (
        "Newer update received",
        "The supplier changed the update after this answer was approved. The answer to the "
        "older version is not sent.",
    ),
    "no_longer_needed": ("No longer needed", "The matter was settled before this was sent."),
    "actor_not_permitted": (
        "Sender's access ended",
        "Someone who requested or approved this message no longer has the right to. An access "
        "administrator can restore it, or the message needs a new approval.",
    ),
    # ── the connection and its owners ──────────────────────────────────────────
    "connection_unknown": ("Connection missing", "This account is not registered."),
    "connection_revoked": (
        "Connection revoked",
        "The connection was revoked. Nothing more is sent through it.",
    ),
    "connection_disabled": (
        "Connection disabled",
        "The connection is switched off. A connection administrator can enable it.",
    ),
    "account_changed": ("Account changed", "The connection now belongs to another account."),
    "owner_required": (
        "Connection needs an owner",
        "The connection has no accountable owner. A connection administrator can assign one.",
    ),
    "owner_review": (
        "Connection owner needs review",
        "The connection owner's access has ended. A connection administrator can assign "
        "another owner.",
    ),
    "not_ready": (
        "Connection not ready",
        "The connection has not passed its local check. Finish its setup first.",
    ),
    "authorisation_expired": (
        "Authorisation expired",
        "The connection's authorisation has run out. A connection administrator can renew it.",
    ),
    "operation_not_allowed": (
        "Not allowed on this connection",
        "This connection is not set up for this kind of message.",
    ),
    "outlet_not_routed": (
        "Outlet not connected",
        "The connection no longer serves this outlet.",
    ),
    "outlet_inactive": ("Outlet inactive", "The outlet is not active."),
    "outlet_owner_required": (
        "Outlet needs an owner",
        "The outlet has no accountable owner. An organisation administrator can assign one.",
    ),
    "outlet_owner_review": (
        "Outlet owner needs review",
        "The outlet owner's access has ended. An organisation administrator can assign "
        "another owner.",
    ),
    "connection_changed": (
        "Connection changed",
        "The connection was changed while this was being sent. It is checked and tried again.",
    ),
    # ── transport ──────────────────────────────────────────────────────────────
    "worker_lost": (
        "Interrupted",
        "The worker stopped before anything was sent. The job was put back in the queue.",
    ),
    "engine_unavailable": (
        "Workflow engine unavailable",
        "The workflow engine could not be reached. Nothing was sent.",
    ),
    "engine_no_answer": (
        "Workflow engine did not answer",
        "The workflow engine did not answer in time, before anything was sent.",
    ),
    "engine_failed": (
        "Workflow failed",
        "The workflow could not pass the job on. Nothing was sent.",
    ),
    "provider_unreachable": (
        "Provider unreachable",
        "The provider could not be reached. Nothing was sent.",
    ),
    "provider_busy": (
        "Provider busy",
        "The provider said it could not take the message. Nothing was sent.",
    ),
    "provider_has_no_record": (
        "Not received by the provider",
        "The provider confirmed it has no record of this message.",
    ),
    "provider_rejected": (
        "Rejected by the provider",
        "The provider refused the message. Fix the cause before trying again.",
    ),
    "provider_reported_failure": (
        "Delivery failed",
        "The provider accepted the message but could not deliver it. A new message needs a "
        "new approval.",
    ),
    "no_answer": (
        "Outcome unknown",
        "The connection was lost while sending, so the message may have gone out. Datamatic "
        "is asking the provider before anything else happens.",
    ),
    "unclear_answer": (
        "Outcome unknown",
        "The provider's answer did not say whether the message was taken. Datamatic is asking "
        "again before anything else happens.",
    ),
    "outcome_unconfirmed": (
        "Outcome unconfirmed",
        "The provider could not say whether the message was sent. It is held for a person: "
        "check with the supplier.",
    ),
    "replay_requested": ("Replay requested", "An operator asked for one new attempt."),
    # ── why a replay is not offered ────────────────────────────────────────────
    "in_progress": (
        "Already on its way",
        "This job is queued or being sent. There is nothing to replay.",
    ),
    "already_sent": (
        "Already sent",
        "The provider has this message. Sending it again would duplicate it.",
    ),
    "outcome_unknown": (
        "Outcome unknown",
        "The message may already have been sent, so it is never sent again on a guess.",
    ),
    "provider_failed": (
        "Needs a new message",
        "The provider took this message and could not deliver it. Repeating it would not "
        "help: prepare a new one for approval.",
    ),
    "approval_ended": (
        "Needs a new approval",
        "The approval behind this job no longer stands, so it cannot be sent.",
    ),
    # ── messages held for review ───────────────────────────────────────────────
    "unknown_account": (
        "Unknown account",
        "A message arrived for an account that is not registered. It was not routed to any "
        "outlet.",
    ),
    "ambiguous_scope": (
        "Outlet unclear",
        "The account serves several outlets and the message did not say which one.",
    ),
    "conflicting_content": (
        "Conflicting copies",
        "The same message arrived twice with different content. The first copy was kept.",
    ),
    "unknown_operation": (
        "Unknown receipt",
        "A receipt arrived for something Datamatic did not send.",
    ),
    "wrong_account": (
        "Receipt from another account",
        "A receipt named a message that was sent from a different account.",
    ),
    "unknown_attempt": (
        "Unknown attempt",
        "A receipt named an attempt that never sent anything.",
    ),
    "conflicting_receipt": (
        "Conflicting receipts",
        "The provider reported opposite results for the same message. The first was kept.",
    ),
    # ── the runtime ────────────────────────────────────────────────────────────
    "unreachable": ("No answer", "It did not answer the last check."),
    "part_not_ready": ("Not ready", "It answered the last check, but said that it is not ready."),
    "engine_down": ("Not known", "The engine is not answering, so this is not known."),
    "runtime_down": ("Not tested", "The round trip waits until the parts it needs are up."),
    "workflow_inactive": (
        "Workflow not active",
        "The engine is running but the Dispatch workflow is not active in it.",
    ),
    "wrong_answer": (
        "Unexpected answer",
        "The round trip came back with something other than the signed question.",
    ),
}

UNEXPLAINED = ("Needs attention", "An administrator needs to look at this.")


def explain(code: str) -> tuple[str, str]:
    return REASONS.get(code, UNEXPLAINED)
