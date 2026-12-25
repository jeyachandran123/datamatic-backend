"""Typed error responses. Fixed wording only: never exception text, paths or stack traces."""

from __future__ import annotations

from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException


class ErrorBody(BaseModel):
    status: Literal["error"]
    code: str
    message: str
    request_id: str | None


_BY_STATUS = {
    404: ("not_found", "Not found."),
    405: ("method_not_allowed", "Method not allowed."),
}


def error_response(status: int, code: str, message: str, request_id: str | None) -> JSONResponse:
    body = ErrorBody(status="error", code=code, message=message, request_id=request_id)
    return JSONResponse(status_code=status, content=body.model_dump())


def _request_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code, message = _BY_STATUS.get(exc.status_code, ("request_failed", "The request failed."))
        return error_response(exc.status_code, code, message, _request_id(request))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(
            422, "invalid_request", "The request was not valid.", _request_id(request)
        )
