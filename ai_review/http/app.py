"""FastAPI application factory (design §5).

``create_app`` wires the routers (gate checks and reviews, GitLab events), problem details for every error,
the OpenAPI document at ``/v1/openapi.json`` (generated from the code; no interactive docs) and the probes:
``/healthz`` answers while the process runs, ``/readyz`` only once the service can work (database open,
supervisor started) and not while it drains.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

from fastapi import FastAPI
from starlette.responses import JSONResponse

from ai_review import __version__
from ai_review.application.reconfigure import Reconfiguration
from ai_review.application.service import ReviewService
from ai_review.http import configuration, gitlab_events, problem, reviews
from ai_review.http import report as report_api
from ai_review.http.auth import Authenticator
from ai_review.http.gitlab_events import Background
from ai_review.http.report import ReportSources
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
    reconfiguration: Reconfiguration | None = None,
    report: ReportSources | None = None,
) -> ServiceApp:
    app = FastAPI(
        title="AI review service",
        version=__version__,
        description="Tier 2 Review Service: gate checks, reviews, GitLab events, configuration and reports.",
        openapi_url="/v1/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    problem.install(app)
    background = Background()
    app.include_router(reviews.router(service, store, auth, draining))
    app.include_router(gitlab_events.router(service, store, auth, background))
    if reconfiguration is not None:
        app.include_router(configuration.router(reconfiguration, auth, draining))
    if report is not None:
        app.include_router(report_api.router(store=store, sources=report, auth=auth))

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        if not ready():
            return problem.problem_response(503, "not-ready", "The service is not ready.", instance="/readyz")
        return JSONResponse({"status": "ready"})

    return ServiceApp(app=app, background=background)


def openapi_document() -> dict[str, Any]:
    """The service's OpenAPI document without a running service (``make openapi`` writes ``openapi.json``).

    The routers only describe their endpoints here; no handler is called, so stand-ins take the services'
    place. Every router is included, the optional ones too.
    """
    stand_in = cast(Any, object())
    app = create_app(
        service=stand_in, store=stand_in, auth=stand_in, reconfiguration=stand_in, report=stand_in
    )
    return app.app.openapi()


if __name__ == "__main__":  # make openapi
    import json
    import sys

    sys.stdout.buffer.write(json.dumps(openapi_document(), indent=2, ensure_ascii=False).encode() + b"\n")
