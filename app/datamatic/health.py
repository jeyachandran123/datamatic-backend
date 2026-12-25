"""Liveness and (data mode only) readiness.

Liveness says only that this process is up and which service it is. It never
touches the database, so it stays 200 while PostgreSQL is down.

Readiness (DM-02) is mounted only in data mode; the standalone process answers
``/health/ready`` with the usual typed 404 and makes no database attempt. It is
200 only after a fresh check, as the runtime role, confirms the connection, the
expected schema revision and the ``vector`` type, all within two seconds. Any
failure is the same minimal typed 503: which dependency failed, and how, is in
the API's own log, never in the response.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app.datamatic.errors import ErrorBody, error_response

SERVICE_NAME: Literal["datamatic-api"] = "datamatic-api"

router = APIRouter(tags=["Health"])
#: Mounted by the factory in data mode only.
ready_router = APIRouter(tags=["Health"])


class LiveStatus(BaseModel):
    """The process is running and serving requests."""

    model_config = ConfigDict(extra="forbid")

    service: Literal["datamatic-api"]
    status: Literal["live"]


class LegacyHealth(BaseModel):
    """The inherited ``/api/v1/admin/health`` shape, kept for existing consumers."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]
    service: Literal["datamatic-api"]


@router.get(
    "/health/live",
    response_model=LiveStatus,
    operation_id="getLiveStatus",
    summary="Liveness of the Datamatic API process",
)
async def live(response: Response) -> LiveStatus:
    response.headers["Cache-Control"] = "no-store"
    return LiveStatus(service=SERVICE_NAME, status="live")


@router.get(
    "/api/v1/admin/health",
    response_model=LegacyHealth,
    operation_id="getLegacyHealth",
    summary="Inherited liveness path, same meaning as /health/live",
)
async def legacy_health(response: Response) -> LegacyHealth:
    response.headers["Cache-Control"] = "no-store"
    return LegacyHealth(status="ok", service=SERVICE_NAME)


class ReadyStatus(BaseModel):
    """Connected as the runtime role, schema at the expected revision, vector type usable."""

    model_config = ConfigDict(extra="forbid")

    service: Literal["datamatic-api"]
    status: Literal["ready"]


NOT_READY_MESSAGE = "The service is not ready."


@ready_router.get(
    "/health/ready",
    response_model=ReadyStatus,
    operation_id="getReadyStatus",
    summary="Readiness of the Datamatic API's data dependencies (data mode only)",
    description=(
        "Served only in data mode; a standalone process answers 404. Each request runs a "
        "fresh check, bounded to two seconds, that the runtime role can connect, the schema "
        "is at the expected revision and the vector type works."
    ),
    responses={503: {"model": ErrorBody, "description": "A data dependency is not ready."}},
)
async def ready(request: Request) -> ReadyStatus | JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    result = await request.app.state.readiness.check(request_id=request_id)
    if not result.ready:
        response = error_response(503, "not_ready", NOT_READY_MESSAGE, request_id)
        response.headers["Cache-Control"] = "no-store"
        return response
    return JSONResponse(
        ReadyStatus(service=SERVICE_NAME, status="ready").model_dump(),
        headers={"Cache-Control": "no-store"},
    )
