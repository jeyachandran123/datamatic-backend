"""Preview routes (synthetic Today) and the harness's own test controls.

Registered only by :func:`preview_datamatic.app.create_preview_app`. The normal
application's module registry has no entry that could load them, so no setting,
header or query can switch them on there.

Scope is fixed by the synthetic set: the viewer may read the granted outlets only.
A request for any other outlet (listed-but-withdrawn, or unknown) gets the same
typed 403, so the answer reveals nothing about whether the outlet exists. Evidence
is bound to an outlet, trading date, published snapshot and subject; any mismatch
is a 409 with no data.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.datamatic.errors import ErrorBody, error_response
from app.datamatic.today import models as m
from app.datamatic.today.briefing import Built
from preview_datamatic import fixtures

OUTLET_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
SNAPSHOT_PATTERN = r"^snap-[a-z0-9-]{1,80}$"
SUBJECT_PATTERN = r"^(metric|exception):[a-z0-9_-]{1,64}$"
NO_STORE = {"Cache-Control": "no-store"}

DENIED_MESSAGE = "This outlet isn't available to you."
MISMATCH_MESSAGE = (
    "This figure belongs to a different version of Today. Refresh Today and try again."
)
UNAVAILABLE_MESSAGE = "Today is temporarily unavailable."

Fault = Literal["malformed", "unavailable"]


@dataclass
class OutletState:
    scenario: fixtures.DataScenario = "normal"
    delay_ms: int = 0
    fault: Fault | None = None


@dataclass
class Harness:
    """In-memory harness state. Published snapshots are immutable once served."""

    outlets: dict[str, OutletState] = field(default_factory=dict)
    requests: Counter[str] = field(default_factory=Counter)
    published: dict[str, tuple[str, Built]] = field(default_factory=dict)

    def state(self, outlet_id: str) -> OutletState:
        return self.outlets.setdefault(outlet_id, OutletState())

    def publish(self, outlet_id: str) -> Built:
        result = fixtures.built(outlet_id, self.state(outlet_id).scenario)
        snapshot = result.today.snapshot
        if snapshot is not None:
            self.published.setdefault(snapshot.snapshot_id, (outlet_id, result))
        return result

    def reset(self) -> None:
        self.outlets.clear()
        self.requests.clear()


def _harness(request: Request) -> Harness:
    harness: Harness = request.app.state.harness
    return harness


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def _error(request: Request, status: int, code: str, message: str) -> JSONResponse:
    response = error_response(status, code, message, _rid(request))
    response.headers.update(NO_STORE)
    return response


def _granted(outlet_id: str) -> bool:
    return outlet_id in fixtures.sample_set().granted


router = APIRouter(prefix="/api/v1/preview", tags=["Preview (synthetic)"])

ERRORS: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorBody, "description": "The outlet is not in the viewer's scope."},
    503: {"model": ErrorBody, "description": "Today is temporarily unavailable."},
}


@router.get(
    "/outlets",
    response_model=m.OutletsResponse,
    operation_id="getPreviewOutlets",
    summary="Outlets in the preview's fixed synthetic scope",
)
async def outlets(response: Response) -> m.OutletsResponse:
    response.headers.update(NO_STORE)
    meta = fixtures.sample_set()
    return m.OutletsResponse(
        data_label="sample",
        sample_set=meta.sample_set,
        viewer=meta.viewer,
        outlets=list(meta.listed),
        default_outlet_id=meta.default_outlet_id,
    )


@router.get(
    "/today",
    response_model=m.TodayResponse,
    operation_id="getPreviewToday",
    summary="Today for one outlet (synthetic sample)",
    responses=ERRORS,
)
async def today(
    request: Request,
    response: Response,
    outlet_id: Annotated[str, Query(pattern=OUTLET_PATTERN)],
) -> m.TodayResponse | JSONResponse:
    harness = _harness(request)
    harness.requests[f"today:{outlet_id if _granted(outlet_id) else 'other'}"] += 1
    if not _granted(outlet_id):
        return _error(request, 403, "scope_not_available", DENIED_MESSAGE)
    state = harness.state(outlet_id)
    if state.delay_ms:
        await asyncio.sleep(state.delay_ms / 1000)
    if state.fault == "unavailable":
        return _error(request, 503, "unavailable", UNAVAILABLE_MESSAGE)
    if state.fault == "malformed":
        # Deliberately not a TodayResponse: the client must refuse to show any of it.
        return JSONResponse(
            {
                "data_label": "sample",
                "status": "ready",
                "scope": {"outlet_id": outlet_id},
                "performance": {"net_sales": {"value": "twelve thousand"}},
            },
            headers=NO_STORE,
        )
    response.headers.update(NO_STORE)
    return harness.publish(outlet_id).today


@router.get(
    "/today/evidence",
    response_model=m.EvidenceResponse,
    operation_id="getPreviewEvidence",
    summary="Calculation and source records behind one figure or exception",
    responses={
        **ERRORS,
        404: {"model": ErrorBody, "description": "No such figure in this snapshot."},
        409: {"model": ErrorBody, "description": "The snapshot, outlet or date does not match."},
    },
)
async def evidence(
    request: Request,
    response: Response,
    outlet_id: Annotated[str, Query(pattern=OUTLET_PATTERN)],
    trading_date: Annotated[date, Query()],
    snapshot_id: Annotated[str, Query(pattern=SNAPSHOT_PATTERN)],
    subject: Annotated[str, Query(pattern=SUBJECT_PATTERN)],
) -> m.EvidenceResponse | JSONResponse:
    harness = _harness(request)
    harness.requests["evidence"] += 1
    if not _granted(outlet_id):
        return _error(request, 403, "scope_not_available", DENIED_MESSAGE)
    published = harness.published.get(snapshot_id)
    if (
        published is None
        or published[0] != outlet_id
        or published[1].today.scope.trading_date != trading_date
    ):
        # The same answer whether the snapshot is unknown or another outlet's.
        return _error(request, 409, "snapshot_mismatch", MISMATCH_MESSAGE)
    document = published[1].evidence.get(subject)
    if document is None:
        return _error(request, 404, "not_found", "Not found.")
    response.headers.update(NO_STORE)
    return document


# ── harness controls: test runner only, never proxied by the web app ──────────

harness_router = APIRouter(prefix="/harness/v1", include_in_schema=False)


class ScenarioRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outlet_id: Annotated[str, Field(pattern=OUTLET_PATTERN)]
    scenario: fixtures.DataScenario = "normal"
    delay_ms: Annotated[int, Field(ge=0, le=10_000)] = 0
    fault: Fault | None = None


@harness_router.put("/scenario")
async def set_scenario(request: Request, body: ScenarioRequest) -> dict[str, object]:
    state = _harness(request).state(body.outlet_id)
    state.scenario, state.delay_ms, state.fault = body.scenario, body.delay_ms, body.fault
    return {"outlet_id": body.outlet_id, **body.model_dump(exclude={"outlet_id"})}


@harness_router.post("/reset")
async def reset(request: Request) -> dict[str, str]:
    _harness(request).reset()
    return {"status": "reset"}


@harness_router.get("/requests")
async def requests(request: Request) -> dict[str, int]:
    return dict(_harness(request).requests)
