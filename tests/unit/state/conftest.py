"""Fixtures for the SQLite state store: a fresh file per test, a controllable clock, and an integrity check
after every test (test plan §3, U-SQLite store)."""

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ai_review.adapters.state.sqlite import SqliteStateStore
from ai_review.ports.gitlab import MrRef
from ai_review.ports.state import NewConfigRevision, NewReview, ReviewKind, Trigger

MR = MrRef(project_id=4211, mr_iid=57)
OTHER_MR = MrRef(project_id=4211, mr_iid=58)
HEAD = "9f3c2a1e5b7d0000000000000000000000000000"
NEWER = "4e5f6a7b8c9d0000000000000000000000000000"


class Now:
    """The injected wall clock; tests move it."""

    def __init__(self) -> None:
        self.value = datetime(2026, 11, 14, 10, 22, 31, 123000, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **delta: float) -> None:
        self.value += timedelta(**delta)


@pytest.fixture
def now() -> Now:
    return Now()


@pytest.fixture
async def store(tmp_path: Path, now: Now) -> AsyncIterator[SqliteStateStore]:
    async with SqliteStateStore(tmp_path / "ai-review.db", now=now) as opened:
        await opened.add_config_revision(NewConfigRevision(content_sha256="0" * 64, submitted_by="seed"))
        await opened.activate_config_revision(1)
        yield opened
        assert await opened.integrity_check() == []


def new_review(mr: MrRef = MR, head: str = HEAD, **changes: Any) -> NewReview:
    review = NewReview(
        mr=mr,
        project_path="grp/app",
        head_sha=head,
        base_sha="b" * 40,
        start_sha="s" * 40,
        range_from_sha=None,
        kind=ReviewKind.FULL_REVIEW,
        trigger=Trigger.MANUAL_JOB,
        requested_by="dev",
        adapter="anthropic",
        model="claude-sonnet-5-5",
        config_revision=1,
        effective_config={"severity_threshold": "high"},
    )
    return replace(review, **changes)
