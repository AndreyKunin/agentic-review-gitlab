"""The MR's lease for one versioned change (tier-3 §9, plan T7).

``MrLease.take`` waits for the MR's lease and returns it as a ``HeldLease``. While it holds the lease, the
change refreshes it after each GitLab call. It then either commits, which raises the version by one and frees
the lease in one statement, or frees the lease and leaves the version unchanged, when nothing was written.

Fixed in code (tier-3 §9 names them): the wait starts at 0.25 s and doubles at each try, and each wait is
shortened at random by up to half, so that two waiting changes do not wake together. A wait never goes past
the moment when the holder's lease times out (``local_reviews.lease_timeout_seconds``), so the wait ends
within the time-out: either the holder frees the lease, or this change takes it over. No "busy" answer.
"""

import asyncio
import logging
import random
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

from ai_review.application.local_review import LocalReviewRefused
from ai_review.ports.gitlab import MrRef
from ai_review.ports.state import MrVersionStore

FIRST_WAIT_SECONDS = 0.25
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

    async def refresh(self) -> bool:
        """After each GitLab call (step 4). False when another change took the lease over; the commit's fence
        then refuses this change."""
        return await self.store.refresh_lease(self.mr, self.change)

    async def commit(self) -> int:
        """Step 5: the new version. ``409 version-conflict`` when another change took the lease over while
        this one had stopped: the fence changed nothing, and an error is logged."""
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
        if not await self.store.free_lease(self.mr, self.change):
            log.warning(
                "the lease of MR %s!%s was taken over while change %s held it, before it wrote anything",
                self.mr.project_id, self.mr.mr_iid, self.change,
            )  # fmt: skip


@dataclass
class MrLease:
    """Takes MRs' leases (tier-3 §9, step 2)."""

    store: MrVersionStore
    timeout: timedelta  # local_reviews.lease_timeout_seconds
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    jitter: Callable[[], float] = random.random  # in [0, 1)
    new_change: Callable[[], str] = lambda: f"chg_{secrets.token_hex(8)}"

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
                return HeldLease(self.store, mr, change, attempt.version)
            until_timeout = (attempt.expires_in or timedelta()).total_seconds()
            await self.sleep(max(0.0, min(wait * (1 - self.jitter() / 2), until_timeout)))
            wait *= 2
