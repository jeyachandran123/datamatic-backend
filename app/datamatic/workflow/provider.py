"""The sending side of the one simulated provider (``tests_datamatic/provider_sim.py``).

Classifies what an attempt to send proved. Only an answer that says so is a rejection or a
certain non-delivery; everything that leaves room for doubt is ``unknown`` and is never sent
again until a lookup settles it. No real provider is reachable from here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import httpx

from app.datamatic.workflow.http import code_in

Outcome = Literal["accepted", "rejected", "transient", "unknown"]
Finding = Literal["accepted", "absent", "unanswered"]


@dataclass(frozen=True)
class Answer:
    outcome: Outcome
    code: str | None = None


class SimulatedProvider:
    def __init__(self, http: httpx.AsyncClient, url: str, token: str) -> None:
        self._http = http
        self._url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}

    async def send(
        self, account: str, operation_key: str, attempt: int, recipient: str, payload: Any
    ) -> Answer:
        try:
            response = await self._http.post(
                f"{self._url}/v1/messages",
                headers=self._headers,
                json={
                    "account": account,
                    "operation_key": operation_key,
                    "attempt": attempt,
                    "recipient": recipient,
                    "payload": payload,
                },
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            # No connection was made, so nothing was sent.
            return Answer("transient", "provider_unreachable")
        except httpx.HTTPError:
            return Answer("unknown", "no_answer")
        body = code_in(response)
        if response.status_code == 202 and body.get("operation_key") == operation_key:
            return Answer("accepted")
        # Only an explicit statement that the message was not taken is believed.
        if body.get("accepted") is False:
            if response.status_code in (429, 503):
                return Answer("transient", "provider_busy")
            if response.status_code in (400, 403, 404, 422):
                return Answer("rejected", "provider_rejected")
        return Answer("unknown", "unclear_answer")

    async def look_up(self, account: str, operation_key: str) -> Finding:
        try:
            response = await self._http.get(
                f"{self._url}/v1/messages/{operation_key}",
                headers=self._headers,
                params={"account": account},
            )
        except httpx.HTTPError:
            return "unanswered"
        body = code_in(response)
        if response.status_code == 200 and body.get("operation_key") == operation_key:
            return "accepted"
        if response.status_code == 404 and body.get("known") is False:
            return "absent"
        return "unanswered"
