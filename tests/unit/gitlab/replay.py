"""Serves GitLab 19.6 responses recorded from a real instance (tests/recording/record_gitlab.py)."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ai_review.adapters.gitlab.client import GitLabClient
from ai_review.domain.secrets import SecretValue
from tests.support.fakes import FakeClock

RECORDING = json.loads((Path(__file__).parent / "recordings" / "gitlab-19.json").read_text(encoding="utf-8"))
EXCHANGES: dict[str, Any] = RECORDING["exchanges"]
FINDINGS: dict[str, Any] = RECORDING["findings"]
PROJECT = FINDINGS["project_id"]
MR_IID = FINDINGS["mr_iid"]
BOT = "ai-review-bot"


def recorded(name: str) -> dict[str, Any]:
    exchange: dict[str, Any] = EXCHANGES[name]
    return exchange


def response_of(name: str) -> httpx.Response:
    answer = recorded(name)["response"]
    body = answer["body"]
    content = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return httpx.Response(answer["status"], content=content, headers=answer["headers"])


@dataclass
class Replay:
    """Answers (method, path) with a recorded exchange; requests are kept for assertions."""

    routes: Mapping[tuple[str, str], str | list[str]]
    seen: list[httpx.Request] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        key = (request.method, request.url.raw_path.split(b"?")[0].decode())  # encoded, as GitLab receives it
        if key not in self.routes:
            raise AssertionError(f"unexpected call {key}")
        names = self.routes[key]
        # successive calls get successive recordings
        name = names if isinstance(names, str) else names.pop(0) if len(names) > 1 else names[0]
        return response_of(name)

    def client(self, clock: FakeClock | None = None) -> GitLabClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return GitLabClient(
            base_url="http://localhost",
            token=SecretValue("glpat-test-token"),
            http=http,
            clock=clock or FakeClock(),
        )


def path(name: str) -> str:
    value: str = recorded(name)["request"]["path"]
    return value
