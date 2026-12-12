"""Configuration endpoints (design §5.4; plan step 16 part A) — administrators only.

``GET /v1/configuration`` returns the active ``defaults.yaml`` as it was submitted, with ``ETag: "rev-<n>"``;
``PUT /v1/configuration`` replaces it — ``If-Match`` with that ETag is required (``428`` without it, ``412``
when another change came first), the file is checked as a dry run (``422`` with ``errors[]``, each naming the
setting and line), stored as the pending revision, and the service restarts itself with it (``202`` with
``Location`` of the revision). ``GET /v1/configuration/revisions[/{n}]`` shows the history; ``?wait=`` on one
revision long-polls until it is no longer pending.
"""

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request, Response
from starlette.responses import JSONResponse

from ai_review.application.reconfigure import Reconfiguration, ReconfigurationError, Unprocessable, etag
from ai_review.http.auth import ADMIN_TOKEN, Authenticator
from ai_review.http.problem import Problem
from ai_review.http.reviews import _time, _wait, never
from ai_review.ports.state import ConfigRevision, ConfigStatus

MAX_CONFIG_BYTES = 256 * 1024  # as a defaults.yaml read from disk (config/loader.py)
YAML_TYPES = {"application/yaml", "application/x-yaml", "text/yaml", "text/x-yaml", "application/json"}
MAX_WAIT_S = 60


def view(revision: ConfigRevision) -> dict[str, Any]:
    return {
        "revision": revision.revision,
        "status": revision.status.value,
        "submitted_by": revision.submitted_by,
        "submitted_at": _time(revision.submitted_at),
        "applied_at": _time(revision.applied_at),
        "summary": revision.summary,
        "error": revision.error,
    }


def _pointer(field: str) -> str:
    """``review.focus[0]`` → ``/review/focus/0``."""
    if not field:
        return ""
    return "/" + field.replace("[", ".").replace("]", "").replace(".", "/")


def _problem(error: ReconfigurationError) -> Problem:
    errors: list[dict[str, str]] = []
    if isinstance(error, Unprocessable):
        errors = [{"pointer": _pointer(p.field), "detail": str(p)} for p in error.problems]
    return Problem(error.status, error.problem, error.detail, errors=errors)


def router(
    reconfiguration: Reconfiguration, auth: Authenticator, draining: Callable[[], bool] = never
) -> APIRouter:
    api = APIRouter(prefix="/v1")

    @api.get(
        "/configuration", responses={200: {"content": {"application/yaml": {}}}}, openapi_extra=ADMIN_TOKEN
    )
    async def get_configuration(request: Request) -> Response:
        """The active defaults.yaml, with its ETag."""
        await auth.admin_caller(request.headers)
        try:
            active, content = await reconfiguration.active()
        except ReconfigurationError as error:
            raise _problem(error) from None
        return Response(content, media_type="application/yaml", headers={"ETag": etag(active.revision)})

    @api.put("/configuration", status_code=202, openapi_extra=ADMIN_TOKEN)
    async def put_configuration(request: Request, response: Response) -> dict[str, Any]:
        """Replace defaults.yaml; the service restarts with it."""
        caller = await auth.admin_caller(request.headers)
        media = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if media not in YAML_TYPES:
            raise Problem(
                415, "unsupported-media-type", "Send the file as application/yaml or application/json."
            )
        content = await request.body()
        if len(content) > MAX_CONFIG_BYTES:
            raise Problem(
                413, "request-too-large", f"defaults.yaml may not be larger than {MAX_CONFIG_BYTES} bytes."
            )
        try:
            revision = await reconfiguration.submit(
                content, if_match=request.headers.get("if-match"), submitted_by=caller.username
            )
        except ReconfigurationError as error:
            raise _problem(error) from None
        response.headers["Location"] = f"/v1/configuration/revisions/{revision.revision}"
        return view(revision)

    @api.get("/configuration/revisions", openapi_extra=ADMIN_TOKEN)
    async def list_revisions(request: Request) -> dict[str, Any]:
        """Every revision, the newest first."""
        await auth.admin_caller(request.headers)
        return {"items": [view(r) for r in await reconfiguration.revisions()]}

    @api.get("/configuration/revisions/{number}", openapi_extra=ADMIN_TOKEN)
    async def get_revision(
        number: int, request: Request, wait: Annotated[int, Query(ge=0, le=MAX_WAIT_S)] = 0
    ) -> JSONResponse:
        """One revision; `?wait=` until it is active or rejected."""
        await auth.admin_caller(request.headers)

        async def load() -> ConfigRevision:
            try:
                return await reconfiguration.revision(number)
            except ReconfigurationError as error:
                raise _problem(error) from None

        found = await _wait(load, lambda r: r.status is not ConfigStatus.PENDING, wait, draining)
        return JSONResponse(view(found))

    return api
