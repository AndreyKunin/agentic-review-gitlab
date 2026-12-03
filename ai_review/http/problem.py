"""RFC 9457 problem details (design §5.1): every error answer is ``application/problem+json``.

``type`` is a relative URI naming the problem (``/v1/problems/<name>``), ``title`` the status's text,
``detail`` a sentence our own code wrote — never a stack trace, SQL, a file path or a secret. Invalid input
lists each field in ``errors`` with a JSON pointer. Anything unexpected is a 500 whose detail names only the
request id the log carries.
"""

import logging
import uuid
from collections.abc import Sequence
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse

from ai_review.application.service import ServiceError

log = logging.getLogger("ai_review.http")
MEDIA_TYPE = "application/problem+json"


class Problem(Exception):
    """An error answer: status, problem name, our own detail sentence, optional field errors."""

    def __init__(
        self,
        status: int,
        name: str,
        detail: str,
        *,
        errors: Sequence[dict[str, str]] = (),
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.name = name
        self.detail = detail
        self.errors = list(errors)
        self.headers = headers or {}


def problem_response(
    status: int,
    name: str,
    detail: str,
    *,
    instance: str,
    errors: Sequence[dict[str, str]] = (),
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": f"/v1/problems/{name}",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "detail": detail,
        "instance": instance,
    }
    if errors:
        body["errors"] = list(errors)
    return JSONResponse(body, status_code=status, media_type=MEDIA_TYPE, headers=headers)


def _pointer(location: Sequence[Any]) -> str:
    parts = [str(p) for p in location if p not in ("body", "query", "path", "header")]
    return "/" + "/".join(parts) if parts else ""


def install(app: FastAPI) -> None:
    """Map every error to problem details."""

    @app.exception_handler(Problem)
    async def on_problem(request: Request, error: Problem) -> JSONResponse:
        return problem_response(
            error.status,
            error.name,
            error.detail,
            instance=request.url.path,
            errors=error.errors,
            headers=error.headers,
        )

    @app.exception_handler(ServiceError)
    async def on_service_error(request: Request, error: ServiceError) -> JSONResponse:
        return problem_response(error.status, error.problem, error.detail, instance=request.url.path)

    @app.exception_handler(RequestValidationError)
    async def on_invalid(request: Request, error: RequestValidationError) -> JSONResponse:
        errors = [
            {"pointer": _pointer(e.get("loc", ())), "detail": str(e.get("msg", "invalid"))}
            for e in error.errors()
        ]
        return problem_response(
            400,
            "invalid-request",
            "The request is not valid; see errors.",
            instance=request.url.path,
            errors=errors,
        )

    @app.exception_handler(StarletteHTTPException)
    async def on_http(request: Request, error: StarletteHTTPException) -> JSONResponse:
        names = {404: "not-found", 405: "method-not-allowed", 415: "unsupported-media-type"}
        detail = {404: "No such resource.", 405: "This method is not allowed here."}.get(
            error.status_code, HTTPStatus(error.status_code).phrase
        )
        return problem_response(
            error.status_code, names.get(error.status_code, "http-error"), detail, instance=request.url.path
        )

    @app.exception_handler(Exception)
    async def on_bug(request: Request, error: Exception) -> JSONResponse:
        reference = f"req_{uuid.uuid4().hex[:12]}"
        log.exception("unexpected error %s on %s %s", reference, request.method, request.url.path)
        return problem_response(
            500, "internal-error", f"Internal error (reference {reference}).", instance=request.url.path
        )
