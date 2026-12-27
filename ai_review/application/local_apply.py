"""Tier 3: applying one review result to an MR (design §4.12, §4.7; plan T9).

``ai_review_submit`` sends all changes at once. The service applies them as one versioned change:

1. The fingerprint's signature must be the brief's (the client cannot change the MR, the version or the
   fingerprint), and the result's format must hold (``local_validation.py``). Neither needs the lease.
2. It takes the MR's lease (``mr_lease.py``) and keeps it while it works. The refresh after each GitLab call
   stops the publish with ``409 version-conflict`` when another change took the lease over.
3. The version must still be ``N`` and the discussion fingerprint, read again from GitLab, still ``D``:
   otherwise ``409 version-conflict``. The MR must be open (``409 mr-closed``) and its head the reviewed one
   (``409 head-moved``). The rechecks and judgments must name labels of the brief (``422``).
4. It publishes with Tier 2's rules (``steps/publish.py``): every finding at or above the result's
   ``severity_threshold`` gets a thread (no limit on their number; design §10 Q-21), every note carries the
   attribution (design §4.13), and every text goes through ``safe_text``. Tier 3 has no gate (design §3.5):
   the state block records none, and the summary note has no verdict line; a team that wants merges blocked
   turns on GitLab's "All threads must be resolved". The finding ids are computed from file, key and
   evidence. A finding of the category ``secret`` is masked first (``masked``): none of the agent's text is
   posted or stored, and a signed tag stands for its evidence. No Secret Detection report is read (design
   §4.11).
5. It commits: the version goes to ``N+1`` and the lease is freed in one statement.

Every write to GitLab changes the version: once a request other than GET was sent, the change commits even
when GitLab broke it off, and the answer is ``502 partly-applied`` with the new version. Before any write, a
GitLab failure frees the lease and answers ``503``, and the same result may be sent again.

The service reads no diff, so the summary note's title has no file counts, a thread's old path is its file's
path, and Tier 2's "secret detection did not run" warning is not shown: the agent checks for secrets itself.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from ai_review.application.local_review import (
    LocalFinding,
    LocalResult,
    LocalReviewRefused,
    discussion_fingerprint,
    open_finding_labels,
    thread_labels,
)
from ai_review.application.local_validation import label_problems, parse_result
from ai_review.application.mr_lease import MrLease, version_conflict
from ai_review.application.steps.model import (
    CandidateSubmission,
    EngineResult,
    FindingData,
    PreparedReview,
    Recheck,
    RepliesResult,
    ReplyJudgment,
    UsageData,
    VerifyResult,
)
from ai_review.application.steps.publish import NoteAttribution, PublishOutcome, publish
from ai_review.application.steps.replies import people_replies, to_judge
from ai_review.application.threads import ThreadRules
from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import normalise_evidence
from ai_review.domain.review_state import Requester, ReviewState
from ai_review.domain.signing import Purpose, Signer
from ai_review.ports.gitlab import BotThread, GitLabError, GitLabErrorKind, GitLabPort, MrRef, MrSnapshot
from ai_review.ports.state import MrStateStore

SOURCE = "local review"  # FindingData.source of a finding the developer's agent reported
AGENT_CHARS = 100  # the agent's and the model's names, as the visible line shows them

# A secret the agent found is posted with these texts only (``masked``)
SECRET_KEY = (
    "secret"  # the category the service gives a masked finding: its key, as Tier 2's secret findings'
)
SECRET_TITLE = "A secret in the code"
SECRET_EXPLANATION = (
    "The reviewing agent found a secret here: a key, a token, a password or a connection string. It is not "
    "shown in this note. Removing it in a later commit does not remove it from the Git history."
)
SECRET_BRIEF = "A secret is committed. Anyone who can read the repository or its history can use it."
SECRET_FIX = "Remove the secret from the code and rotate it: treat it as leaked."
# A judgment on a secret's thread is posted with these reasons only (``judgments``), by outcome
SECRET_REASONS = {
    "accepted": "The reason given shows that this secret needs no fix.",
    "disputed": "The secret is still in the code: remove it and rotate it, and treat it as leaked.",
    "no_claim": "",
}
SECRET_TAG_CHARS = 16  # of the signature that stands for the evidence: 64 bits, enough to tell secrets apart

log = logging.getLogger(__name__)


class WatchedGitLab(GitLabPort, Protocol):
    """GitLab for one publish: refreshes the lease after each request, and tells whether it wrote."""

    wrote: bool


class PublishingGitLab(Protocol):
    def watched(self, after_call: Callable[[], Awaitable[object]]) -> WatchedGitLab: ...


@dataclass(frozen=True)
class Submission:
    """What ``ai_review_submit`` brings: the brief's version, fingerprint and signature, the reviewed head,
    and the result as the agent sent it (checked here)."""

    version: int
    fingerprint: str
    fingerprint_signature: str
    head_sha: str
    result: Any
    agent: str | None = None
    model: str | None = None


class Applied(BaseModel):
    """The answer to a complete publish (design §4.12)."""

    model_config = ConfigDict(frozen=True)

    version: int
    summary_note_url: str | None  # None: nothing is open, so the note is out of sight
    new_threads: int
    replies: int
    resolved: int
    reopened: int
    summary_only: int  # open findings below the threshold: a summary row without a thread
    moved_to_mr: tuple[str, ...]  # GitLab would not place them on their line


@dataclass
class LocalApplyService:
    gitlab: PublishingGitLab
    state_store: Callable[[GitLabPort], MrStateStore]  # the summary note's store over a given GitLab
    lease: MrLease
    signer: Signer
    focus: tuple[str, ...]  # review.focus of defaults.yaml: the order of ties (the result does not carry it)

    async def apply(self, mr: MrRef, user_id: int, username: str, submission: Submission) -> Applied:
        """Apply ``submission`` for the signed-in person, or ``LocalReviewRefused`` with design §5.8's
        status."""
        if not self.signer.verify(
            submission.fingerprint_signature,
            Purpose.FINGERPRINT,
            mr.project_id,
            mr.mr_iid,
            submission.version,
            submission.fingerprint,
        ):
            raise LocalReviewRefused(
                422,
                "brief-mismatch",
                "The version, the fingerprint or its signature is not what the brief gave. Get a new brief.",
            )
        parsed = parse_result(submission.result)
        if isinstance(parsed, list):
            raise _invalid(parsed)
        held = await self.lease.take(mr)
        gitlab = self.gitlab.watched(held.refresh)
        attribution = NoteAttribution(
            self.signer,
            Requester(user_id, username, held.version + 1),
            agent=_name(submission.agent),
            model=_name(submission.model),
        )
        try:
            async with held.kept():  # a slow GitLab request does not let the lease time out
                snapshot, published = await self._publish(
                    mr, submission, parsed, gitlab, held.version, attribution
                )
        except BaseException as error:  # also the lease taken over: a refresh stops the publish (409)
            if not gitlab.wrote:
                await held.free()
                if isinstance(error, GitLabError):
                    raise _gitlab_refusal(error) from None
                raise
            version = await held.commit()  # every write changes the version (design §4.12)
            log.warning(
                "the publish of MR %s!%s for %s was broken off; the MR is at version %d",
                mr.project_id, mr.mr_iid, username, version,
            )  # fmt: skip
            if isinstance(error, GitLabError):
                raise LocalReviewRefused(
                    502,
                    "partly-applied",
                    f"GitLab broke off the publish. The MR's review is now version {version}: redo the "
                    "review.",
                    version=version,
                ) from None
            raise
        version = await held.commit()
        applied = await _answer(gitlab, mr, snapshot, published, version)
        log.info(
            "published MR %s!%s for %s (user %d): version %d, %d new threads, %d replies, %d summary rows",
            mr.project_id, mr.mr_iid, username, user_id, version, applied.new_threads, applied.replies,
            applied.summary_only,
        )  # fmt: skip
        return applied

    async def _publish(
        self,
        mr: MrRef,
        submission: Submission,
        result: LocalResult,
        gitlab: WatchedGitLab,
        version: int,
        attribution: NoteAttribution,
    ) -> tuple[MrSnapshot, PublishOutcome]:
        if version != submission.version:
            raise version_conflict()
        store = self.state_store(gitlab)
        snapshot = await gitlab.get_merge_request(mr)
        discussions = await gitlab.list_discussions(mr)
        if discussion_fingerprint(discussions) != submission.fingerprint:
            raise version_conflict()
        if snapshot.state != "opened":
            raise LocalReviewRefused(
                409,
                "mr-closed",
                "The MR was merged or closed. Nothing was published: save the review to a file.",
            )
        if snapshot.head_sha != submission.head_sha:
            raise LocalReviewRefused(
                409, "head-moved", "The MR has new commits since the brief. Redo the review on the new head."
            )
        if snapshot.diff_refs is None:  # GitLab writes the diff again (the target moved)
            raise LocalReviewRefused(
                409, "mr-not-ready", "GitLab is still preparing the MR. Try again shortly."
            )
        threads = await gitlab.list_bot_threads(mr)
        state = (await store.load(mr, threads)).state
        recheck_labels = open_finding_labels(state)
        judge_labels = thread_labels(state, threads)
        problems = label_problems(result, recheck_labels, judge_labels)
        if problems:
            raise _invalid(problems)
        engine = engine_result(result, snapshot, state, threads, recheck_labels, judge_labels, self.signer)
        threshold = Severity(result.severity_threshold)
        published = await publish(
            gitlab=gitlab,
            store=store,
            mr=snapshot,
            result=engine,
            # every finding at or above the threshold gets a thread, and nothing else does (design §4.11)
            rules=ThreadRules(
                severity_threshold=threshold, fail_on=threshold, max_inline_comments=None, focus=self.focus
            ),
            attribution=attribution,
        )
        return snapshot, published


def engine_result(
    result: LocalResult,
    snapshot: MrSnapshot,
    state: ReviewState | None,
    threads: list[BotThread],
    recheck_labels: dict[str, Any],
    judge_labels: dict[str, Any],
    signer: Signer,
) -> EngineResult:
    """The parts of an ``EngineResult`` that ``publish`` reads, from the agent's result. Ids are computed
    (``FindingData.from_submission``), a secret's after it is masked; a finding given twice counts once."""
    refs = snapshot.diff_refs
    assert refs is not None  # refused before as mr-not-ready
    confirmed: dict[str, FindingData] = {}
    for submitted in result.findings:
        finding = FindingData.from_submission(masked(submitted, signer), SOURCE).model_copy(
            update={"commit": snapshot.head_sha}
        )
        confirmed.setdefault(finding.id, finding)
    rechecked = tuple(
        Recheck(id=recheck_labels[r.id.strip()], status=r.status, line=r.line, reason=r.reason.strip())
        for r in result.rechecks
    )
    return EngineResult(
        prepared=PreparedReview(
            kind="re_review" if state is not None and state.last_reviewed_sha else "full",
            head_sha=snapshot.head_sha,
            base_sha=refs.base_sha,
            merge_base=refs.base_sha,
            target_sha=refs.start_sha,
            changed_files=(),  # the service reads no diff (design §1.2)
            ignored_files=(),
            open_findings=(),
            secrets=(),
            secret_detection_ran=True,  # the agent checks the range for secrets itself (design §4.11)
            repository_map="",
        ),
        scope=None,
        verify=VerifyResult(confirmed=tuple(confirmed.values()), rejected=(), rechecked=rechecked),
        usage=UsageData(),
        replies=RepliesResult(judgments=judgments(result, state, threads, judge_labels)),
        unread=tuple(dict.fromkeys(result.unread)),
    )


def masked(submitted: LocalFinding, signer: Signer) -> CandidateSubmission:
    """A finding the agent marked as a secret (``secret: true``, decided by its reasoning; user decision
    2026-12-25: no word lists or patterns in the service) with nothing the agent wrote (design §4.11, rule
    SEC-3): its value may be in any text, and a note keeps it and goes out in GitLab's emails. Its category
    becomes ``secret`` (``SECRET_KEY``), by which its thread's judgments get a fixed text. The evidence
    becomes a tag signed with the installation's key, so the same secret keeps its finding and no one without
    the key can test guesses of it against the note. File, line, side and severity stay. Other findings are
    unchanged but for the flag."""
    if not submitted.secret:
        return CandidateSubmission(**submitted.model_dump(exclude={"secret"}))
    tag = signer.sign(Purpose.SECRET, submitted.file, normalise_evidence(submitted.evidence))
    return CandidateSubmission(
        severity=submitted.severity,
        category=SECRET_KEY,
        file=submitted.file,
        line=submitted.line,
        side=submitted.side,
        title=SECRET_TITLE,
        explanation_md=SECRET_EXPLANATION,
        brief=SECRET_BRIEF,
        evidence=f"[REDACTED: secret {tag[:SECRET_TAG_CHARS]}]",
        suggestion=SECRET_FIX,
    )


def judgments(
    result: LocalResult, state: ReviewState | None, threads: list[BotThread], judge_labels: dict[str, Any]
) -> tuple[ReplyJudgment, ...]:
    """As Tier 2 decides them (``steps/replies.py``): a thread a person resolved without a reply gets
    ``no_reason`` by code; otherwise the agent's verdict — valid: accepted; no_claim in an open thread:
    no answer; anything else: disputed. A thread without a judgment gets none, and its finding stays open.
    On a secret's thread the reply carries a fixed text, not the agent's reason (``SECRET_REASONS``)."""
    given = {j.id.strip(): j for j in result.judgments}
    by_finding = {finding_id: label for label, finding_id in judge_labels.items()}
    decided: list[ReplyJudgment] = []
    for finding_id, tracked, thread in to_judge(state, threads):
        if not people_replies(thread):
            decided.append(ReplyJudgment(id=finding_id, outcome="no_reason"))
            continue
        judgment = given.get(by_finding.get(finding_id, ""))
        if judgment is None:
            continue
        outcome: Literal["accepted", "disputed", "no_claim"] = (
            "accepted"
            if judgment.verdict == "valid"
            else "no_claim"
            if judgment.verdict == "no_claim" and not thread.resolved
            else "disputed"
        )
        # the agent reads a secret's value and may quote it: a secret's thread gets a fixed text (rule SEC-3)
        reason = SECRET_REASONS[outcome] if tracked.key == SECRET_KEY else judgment.reason.strip()
        decided.append(ReplyJudgment(id=finding_id, outcome=outcome, reason=reason))
    return tuple(decided)


async def _answer(
    gitlab: GitLabPort, mr: MrRef, snapshot: MrSnapshot, published: PublishOutcome, version: int
) -> Applied:
    plan = published.plan
    resolving = {"fixed", "obsolete", "placeholder", "accepted"}
    reopening = {"reappeared", "disputed", "ask_reason"}
    note_url = None
    if published.shown:
        try:
            note = await gitlab.find_summary_note(mr)
        except GitLabError:
            note = None  # published and committed: only the link is missing
        if note is not None and not note.hidden:
            note_url = f"{snapshot.web_url}#note_{note.note_id}"
    return Applied(
        version=version,
        summary_note_url=note_url,
        new_threads=len(plan.new_threads),
        replies=len(plan.replies),
        resolved=sum(1 for r in plan.replies if r.kind in resolving),
        reopened=sum(1 for r in plan.replies if r.kind in reopening),
        summary_only=sum(
            1 for f in plan.findings.values() if f.state is FindingState.OPEN and not f.has_thread
        ),
        moved_to_mr=tuple(published.moved_to_mr),
    )


def _name(text: str | None) -> str | None:
    """The agent's or the model's name for the visible line: one line, cut; shown through ``cell``."""
    if text is None or not text.strip():
        return None
    name = " ".join(text.split())
    return name if len(name) <= AGENT_CHARS else name[: AGENT_CHARS - 1] + "…"


def _invalid(problems: list[str]) -> LocalReviewRefused:
    return LocalReviewRefused(
        422,
        "invalid-result",
        "The result is invalid; nothing was published. Fix every problem listed.",
        problems=problems,
    )


def _gitlab_refusal(error: GitLabError) -> LocalReviewRefused:
    if error.kind in {GitLabErrorKind.NOT_FOUND, GitLabErrorKind.FORBIDDEN}:
        return LocalReviewRefused(404, "mr-not-found", "There is no such MR, or you cannot see it.")
    return LocalReviewRefused(
        503, "gitlab-unavailable", "GitLab could not be reached. Nothing was published."
    )
