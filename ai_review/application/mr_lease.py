"""The MR's lease for one versioned change (design §4.7, plan T7).

``MrLease.take`` waits for the MR's lease and returns it as a ``HeldLease``. While it holds the lease, the
change refreshes it after each GitLab call, and a refresh that finds the lease taken over stops the change
with ``409 version-conflict`` before it writes anything more. While the change works (``HeldLease.kept``), a
timer also refreshes the lease every third of the time-out, so that one slow GitLab request (up to three
attempts of 30 s) does not let the lease time out: only a change that has stopped is taken over. It then
either commits, which raises the version by one and frees the lease in one statement, or frees the lease and
leaves the version unchanged, when nothing was written.

Fixed 2026-12-25 (the review of the Tier 3 MR): the refresh's answer was thrown away, and the lease was
refreshed only between requests, so a publish could lose its lease to a slow request and go on writing beside
the new holder, with the same bot.

Fixed in code (design §4.7 names them): the wait starts at 0.25 s and doubles at each try, and each wait is
shortened at random by up to half, so that two waiting changes do not wake together. A wait never goes past
the moment when the holder's lease times out (``local_reviews.lease_timeout_seconds``), so the wait ends
within the time-out: either the holder frees the lease, or this change takes it over. No "busy" answer.
"""

import asyncio
import contextlib
import logging
import random
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta

from ai_review.application.local_review import LocalReviewRefused
from ai_review.ports.gitlab import MrRef
from ai_review.ports.state import MrVersionStore

FIRST_WAIT_SECONDS = 0.25
BEATS_PER_TIMEOUT = 3  # HeldLease.kept refreshes the lease this many times per time-out
VERSION_CONFLICT = "The MR's review has changed since your brief. Redo the review."

log = logging.getLogger(__name__)


def version_conflict() -> LocalReviewRefused:
    return LocalReviewRefused(409, "version-conflict", VERSION_CONFLICT)


@dataclass
class HeldLease:
    """The lease of ``mr`` while ``change`` holds it. ``version`` is the MR's version when it was taken."""

    store: MrVersionStore
    mr: MrRef
    change: str
    version: int
    timeout: timedelta = timedelta(seconds=30)
    beat: Callable[[float], Awaitable[None]] = field(default=asyncio.sleep, repr=False)
    ended: bool = False  # committed or freed: GitLab calls after it (the answer's) refresh nothing

    async def refresh(self) -> None:
        """After each GitLab call (step 4), so before the next: ``409 version-conflict`` when another change
        took the lease over. The change then writes nothing more, and its commit's fence refuses it."""
        if self.ended:
            return
        if not await self.store.refresh_lease(self.mr, self.change):
            log.error(
                "the lease of MR %s!%s was taken over while change %s held it; it stops",
                self.mr.project_id, self.mr.mr_iid, self.change,
            )  # fmt: skip
            raise version_conflict()

    @contextlib.asynccontextmanager
    async def kept(self) -> AsyncIterator[None]:
        """While the change works: the lease is refreshed every third of the time-out, also during one long
        GitLab request. A refresh that finds the lease taken over ends the timer; the next refresh after a
        GitLab call then stops the change. A refresh that fails is logged and the timer goes on: its error
        must not become the result of a change that finished (fixed 2026-12-25, the review of the Tier 3 MR);
        a store that stays down stops the change at its next refresh or at its commit."""

        async def keep() -> None:
            while True:
                try:
                    if not await self.store.refresh_lease(self.mr, self.change):
                        return
                except Exception:
                    log.warning(
                        "the lease of MR %s!%s could not be refreshed by its timer; it tries again",
                        self.mr.project_id, self.mr.mr_iid, exc_info=True,
                    )  # fmt: skip
                await self.beat(self.timeout.total_seconds() / BEATS_PER_TIMEOUT)

        timer = asyncio.create_task(keep())
        try:
            yield
        finally:
            timer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await timer

    async def commit(self) -> int:
        """Step 5: the new version. ``409 version-conflict`` when another change took the lease over while
        this one had stopped: the fence changed nothing, and an error is logged."""
        self.ended = True
        version = await self.store.commit_lease(self.mr, self.change)
        if version is None:
            log.error(
                "the lease of MR %s!%s was taken over while change %s held it; its version was not changed",
                self.mr.project_id, self.mr.mr_iid, self.change,
            )  # fmt: skip
            raise version_conflict()
        return version

    async def free(self) -> None:
        """Step 6: nothing was written; the version stays."""
        self.ended = True
        if not await self.store.free_lease(self.mr, self.change):
            log.warning(
                "the lease of MR %s!%s was taken over while change %s held it, before it wrote anything",
                self.mr.project_id, self.mr.mr_iid, self.change,
            )  # fmt: skip


@dataclass
class MrLease:
    """Takes MRs' leases (design §4.7, step 2)."""

    store: MrVersionStore
    timeout: timedelta  # local_reviews.lease_timeout_seconds
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    jitter: Callable[[], float] = random.random  # in [0, 1)
    new_change: Callable[[], str] = lambda: f"chg_{secrets.token_hex(8)}"
    beat: Callable[[float], Awaitable[None]] = asyncio.sleep  # HeldLease.kept's timer

    async def take(self, mr: MrRef) -> HeldLease:
        change = self.new_change()
        wait = FIRST_WAIT_SECONDS
        while True:
            attempt = await self.store.take_lease(mr, change, self.timeout)
            if attempt.taken:
                if attempt.previous_owner is not None:
                    log.warning(
                        "the lease of MR %s!%s timed out and was taken over from change %s by change %s",
                        mr.project_id, mr.mr_iid, attempt.previous_owner, change,
                    )  # fmt: skip
                log.info("change %s holds the lease of MR %s!%s", change, mr.project_id, mr.mr_iid)
                return HeldLease(self.store, mr, change, attempt.version, self.timeout, self.beat)
            until_timeout = (attempt.expires_in or timedelta()).total_seconds()
            await self.sleep(max(0.0, min(wait * (1 - self.jitter() / 2), until_timeout)))
            wait *= 2
