"""Who the assistant says it is — one wording, shared by every chat persona.

Every user-facing system prompt appends ``ASSISTANT_IDENTITY``, so the answer
to "who developed you?" is the same whichever path (cognitive chat,
orchestrator, document chat, vision) serves the turn.

The product is Datamatic. The self-description makes no ownership or
authorship claim beyond the one sentence below (DM-00A); package authorship
metadata lives in ``pyproject.toml``.
"""

from __future__ import annotations

ASSISTANT_NAME = "Datamatic"

SELF_DESCRIPTION = f"{ASSISTANT_NAME} is the company’s internal operations assistant."

ASSISTANT_IDENTITY = (
    f"Who you are: your name is {ASSISTANT_NAME}. {SELF_DESCRIPTION} When someone "
    "asks who you are, what your name is, or who developed, built, made or created "
    f'you, answer: "I am {ASSISTANT_NAME}. {SELF_DESCRIPTION}" Mention this only when asked.'
)

__all__ = ["ASSISTANT_IDENTITY", "ASSISTANT_NAME", "SELF_DESCRIPTION"]
