"""Reconfiguration without redeploying, Tier 2 (design §5.4; plan step 16 part A).

The active ``defaults.yaml`` is a revision: its file on the volume (``RevisionFiles``) and its row in
``config_revisions``. An operator replaces it through the API:

1. ``submit`` — the request must name the revision it was based on (``If-Match: "rev-<n>"``, the ``ETag`` of
   ``GET``); the candidate is checked as a dry run (schema, its secrets from its provider, the model
   adapter's environment — ``CandidateChecker``); it is stored as the one ``pending`` revision and the service
   is asked to restart (``restart``: drain at a step boundary, then re-execute in place).
2. At start (``plan_start``) the service takes, in this order: the seed file when its content changed since
   the last seed it applied (design §9.1 — a restart with an unchanged seed never undoes a change made
   through the API); else the pending revision; else the active one.
3. Starting with a pending revision that fails (``start_failed``) rejects it, keeping the error, and the
   service starts with the previous active revision — a bad configuration never leaves it down. A started
   pending revision becomes active (``start_succeeded``); the one before is superseded.
"""

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ai_review.ports.config import CandidateChecker, ConfigProblem, RevisionFiles, RevisionUnavailable
from ai_review.ports.state import (
    ConfigRevision,
    ConfigStatus,
    NewConfigRevision,
    StateStore,
    StateStoreError,
)

SEED = "seed"


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def etag(revision: int) -> str:
    return f'"rev-{revision}"'


class ReconfigurationError(Exception):
    status = 400
    problem = "bad-request"

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class PreconditionRequired(ReconfigurationError):
    status, problem = 428, "precondition-required"


class PreconditionFailed(ReconfigurationError):
    status, problem = 412, "precondition-failed"


class Busy(ReconfigurationError):
    status, problem = 409, "configuration-pending"


class NoSuchRevision(ReconfigurationError):
    status, problem = 404, "not-found"


class Unprocessable(ReconfigurationError):
    status, problem = 422, "invalid-configuration"

    def __init__(self, problems: Sequence[ConfigProblem]) -> None:
        super().__init__("The configuration cannot be applied; see errors.")
        self.problems = tuple(problems)


@dataclass(frozen=True)
class StartPlan:
    """The revision a start uses: its number, its file, and whether it still has to prove it can start."""

    revision: int
    content: bytes
    pending: bool


@dataclass
class Reconfiguration:
    store: StateStore
    files: RevisionFiles
    checker: CandidateChecker
    restart: Callable[[], None] = lambda: None  # drain at a step boundary, then re-execute (``serve``)

    async def active(self) -> tuple[ConfigRevision, bytes]:
        revisions = await self.store.config_revisions()
        found = next((r for r in revisions if r.status is ConfigStatus.ACTIVE), None)
        if found is None:
            raise NoSuchRevision("There is no active configuration yet.")
        return found, self.files.read(found.revision, found.content_sha256)

    async def revisions(self) -> list[ConfigRevision]:
        return list(reversed(await self.store.config_revisions()))  # the newest first

    async def revision(self, number: int) -> ConfigRevision:
        found = next((r for r in await self.store.config_revisions() if r.revision == number), None)
        if found is None:
            raise NoSuchRevision(f"There is no configuration revision {number}.")
        return found

    async def submit(self, content: bytes, *, if_match: str | None, submitted_by: str) -> ConfigRevision:
        """A new pending revision, then a restart; raises the reason it cannot be."""
        if not if_match:
            raise PreconditionRequired(
                "If-Match is required: send the ETag of GET /v1/configuration, so a change made meanwhile is "
                "not overwritten."
            )
        current, old = await self.active()
        if if_match.strip() != etag(current.revision):
            raise PreconditionFailed(
                f"The configuration changed since your GET: the active revision is {current.revision}."
            )
        if any(r.status is ConfigStatus.PENDING for r in await self.store.config_revisions()):
            raise Busy("Another configuration revision is still being applied; try again when it is done.")
        problems = await self.checker.check(content)
        if problems:
            raise Unprocessable(problems)
        try:
            number = await self.store.add_config_revision(
                NewConfigRevision(
                    content_sha256=digest(content),
                    submitted_by=submitted_by,
                    summary=self.checker.summary(old, content),
                )
            )
        except StateStoreError as error:
            raise Busy(str(error)) from error
        self.files.write(number, content)
        self.restart()
        return await self.revision(number)


async def plan_start(store: StateStore, files: RevisionFiles, seed: bytes) -> StartPlan:
    """The revision this start uses (see the module's docstring)."""
    revisions = await store.config_revisions()
    last_seed = next((r for r in reversed(revisions) if r.submitted_by == SEED), None)
    pending = next((r for r in revisions if r.status is ConfigStatus.PENDING), None)
    if last_seed is None or last_seed.content_sha256 != digest(seed):
        if pending is not None:  # the seed wins over an API change that never started (design §9.1)
            await store.reject_config_revision(
                pending.revision, {"detail": "replaced by a changed seed file before it was applied"}
            )
        number = await store.add_config_revision(
            NewConfigRevision(content_sha256=digest(seed), submitted_by=SEED)
        )
        files.write(number, seed)
        return StartPlan(number, seed, pending=True)
    if pending is not None:
        try:
            return StartPlan(
                pending.revision, files.read(pending.revision, pending.content_sha256), pending=True
            )
        except RevisionUnavailable as error:
            await store.reject_config_revision(pending.revision, {"detail": str(error)})
    active = next((r for r in revisions if r.status is ConfigStatus.ACTIVE), None)
    if active is None:  # nothing ever started: the seed again
        number = await store.add_config_revision(
            NewConfigRevision(content_sha256=digest(seed), submitted_by=SEED)
        )
        files.write(number, seed)
        return StartPlan(number, seed, pending=True)
    return StartPlan(active.revision, files.read(active.revision, active.content_sha256), pending=False)


async def start_succeeded(store: StateStore, plan: StartPlan) -> None:
    if plan.pending:
        await store.activate_config_revision(plan.revision)


async def start_failed(
    store: StateStore, files: RevisionFiles, plan: StartPlan, problems: Sequence[str]
) -> StartPlan | None:
    """A pending revision that cannot start is rejected, with why; the start goes on with the active one.
    None when there is nothing to fall back to (the active revision itself, or the first seed, failed)."""
    if not plan.pending:
        return None
    await store.reject_config_revision(plan.revision, {"detail": "; ".join(problems)[:2000]})
    revisions = await store.config_revisions()
    active = next((r for r in revisions if r.status is ConfigStatus.ACTIVE), None)
    if active is None:
        return None
    return StartPlan(active.revision, files.read(active.revision, active.content_sha256), pending=False)
