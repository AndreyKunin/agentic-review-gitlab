"""FastAPI application factory (design §5).

``create_app`` wires the routers (gate checks and reviews, GitLab events), problem details for every error,
the OpenAPI document at ``/v1/openapi.json`` (generated from the code; no interactive docs) and the probes:
``/healthz`` answers while the process runs, ``/readyz`` only once the service can work (database open,
supervisor started) and not while it drains.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, cast

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ai_review import __version__
from ai_review.application.service import ReviewService
from ai_review.http import gitlab_events, mcp_auth, problem, reviews
from ai_review.http.auth import Authenticator
from ai_review.http.gitlab_events import Background
from ai_review.http.mcp import McpEndpoint
from ai_review.ports.state import StateStore


@dataclass
class ServiceApp:
    app: FastAPI
    background: Background = field(default_factory=Background)


def create_app(
    *,
    service: ReviewService,
    store: StateStore,
    auth: Authenticator,
    ready: Callable[[], bool] = lambda: True,
    draining: Callable[[], bool] = lambda: False,  # long polls answer at once: a restart is not held up
) -> ServiceApp:
    app = FastAPI(
        title="AI review service",
        version=__version__,
        description="Tier 2 Review Service: gate checks, reviews and GitLab events.",
        openapi_url="/v1/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    problem.install(app)
    background = Background()
    app.include_router(reviews.router(service, store, auth, draining))
    app.include_router(gitlab_events.router(service, store, auth, background))

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        if not ready():
            return problem.problem_response(503, "not-ready", "The service is not ready.", instance="/readyz")
        return JSONResponse({"status": "ready"})

    return ServiceApp(app=app, background=background)


PROBES = frozenset({"/healthz", "/readyz"})  # the platform calls them over plain HTTP, inside the pod or host


def create_local_app(
    *,
    ready: Callable[[], bool] = lambda: True,
    authorization_server: str | None = None,
    allow_plain_http: bool = False,
    mcp: McpEndpoint | None = None,
) -> FastAPI:
    """The Tier 3 service (design §5.8, §2.1): no REST API, no gate checks that run a review, no webhooks —
    the probes and, with ``authorization_server`` (GitLab as the developers reach it), where to sign in
    (§5.9), and the MCP endpoint ``mcp`` at ``/mcp`` (plan T5; it needs ``authorization_server``). A request
    to ``/mcp`` without a token GitLab and this installation take is answered ``401`` before the SDK sees it.
    Every path but the probes is HTTPS only, unless ``allow_plain_http`` (tests;
    ``AI_REVIEW_ALLOW_PLAIN_HTTP``)."""
    if mcp is not None and authorization_server is None:
        raise ValueError("the MCP endpoint needs the authorization server")
    app = FastAPI(
        title="AI review service",
        version=__version__,
        description="Tier 3 Review Service.",
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    problem.install(app)

    if mcp is not None:
        sign_in = mcp.sign_in

        @app.middleware("http")  # added before https_only, so it runs after it
        async def signed_in(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
        ) -> Response:
            if request.url.path != mcp_auth.MCP_PATH:
                return await call_next(request)
            token = mcp_auth.bearer_token(request)
            if token is not None:
                try:
                    await sign_in.person(token)
                except problem.Problem as refused:
                    if refused.status != 401:  # 403 and 503 reach the tools, which answer them as tool errors
                        return await call_next(request)
                else:
                    return await call_next(request)
            return problem.problem_response(
                401,
                "invalid-token",
                "Sign in with GitLab through your agent's app.",
                instance=request.url.path,
                headers={"WWW-Authenticate": mcp_auth.challenge(request, invalid=token is not None)},
            )

    @app.middleware("http")
    async def https_only(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if request.url.path in PROBES or mcp_auth.transport_allowed(
            request, allow_plain_http=allow_plain_http
        ):
            return await call_next(request)
        return problem.problem_response(
            403, "https-required", "The AI Review Service accepts only HTTPS.", instance=request.url.path
        )

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        if not ready():
            return problem.problem_response(503, "not-ready", "The service is not ready.", instance="/readyz")
        return JSONResponse({"status": "ready"})

    if authorization_server is not None:
        server = authorization_server

        async def metadata(request: Request) -> JSONResponse:
            return JSONResponse(mcp_auth.protected_resource_metadata(request, server))

        for path in (mcp_auth.METADATA_PATH + mcp_auth.MCP_PATH, mcp_auth.METADATA_PATH):
            app.add_api_route(path, metadata, methods=["GET"], include_in_schema=False)

    if mcp is not None:
        app.router.routes.extend(mcp.routes)
    return app


def openapi_document() -> dict[str, Any]:
    """The service's OpenAPI document without a running service (``make openapi`` writes ``openapi.json``).

    The routers only describe their endpoints here; no handler is called, so stand-ins take the services'
    place.
    """
    stand_in = cast(Any, object())
    app = create_app(service=stand_in, store=stand_in, auth=stand_in)
    return app.app.openapi()


if __name__ == "__main__":  # make openapi
    import json
    import sys

    sys.stdout.buffer.write(json.dumps(openapi_document(), indent=2, ensure_ascii=False).encode() + b"\n")
