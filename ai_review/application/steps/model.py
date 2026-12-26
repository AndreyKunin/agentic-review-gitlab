"""Data of the review steps (design §4.3): what each step submits and outputs.

Step outputs are pydantic models, so Tier 2 can save them as JSON with a digest of their inputs and resume
from them (§4.7). ``*Submission`` models are the ``submit_*`` schemas the model fills in; their checks run
before a submission is accepted, so a wrong path or an empty field goes back to the model as a correction.
Secret values never appear here — only where a secret is and which rule found it.
"""

from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from ai_review.domain.findings import BRIEF_CHARS, Finding, Severity, Side
from ai_review.domain.fingerprints import FindingId, check_evidence
from ai_review.domain.scope import AffectedComponent, ExcludedComponent, Scope, is_clean_repository_path
from ai_review.ports.llm import Usage

SeverityName = Literal["critical", "high", "medium", "low"]
ChangeName = Literal["added", "modified", "deleted", "renamed", "copied", "type_changed"]


def _clean_path(value: str) -> str:
    if not is_clean_repository_path(value):
        raise ValueError("must be a path relative to the repository root, with '/' and without '..'")
    return value


def _evidence(value: str) -> str:
    check_evidence(value)
    return value


def _text(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be empty")
    return value


CleanPath = Annotated[str, AfterValidator(_clean_path)]
Text = Annotated[str, AfterValidator(_text)]


class _Data(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class UsageData(_Data):
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0

    @classmethod
    def of(cls, usage: Usage) -> UsageData:
        return cls(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_input_tokens=usage.cached_input_tokens,
        )

    def __add__(self, other: UsageData) -> UsageData:
        return UsageData(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
        )


# ── step 0: prepare ──────────────────────────────────────────────────────────


class ChangedFileData(_Data):
    path: str
    old_path: str | None
    change: ChangeName
    added_lines: int
    removed_lines: int
    binary: bool


class OpenFinding(_Data):
    """A finding from earlier reviews that is still open: rechecked in step 5."""

    id: str
    severity: SeverityName
    file: str
    line: int | None
    title: str
    key: str
    evidence: str
    has_thread: bool
    found_sha: str | None = None  # the commit it was raised on: the recheck shows that code too
    # the finding as the reviewer posted it, and what people replied in its thread ("@user: text"): the
    # recheck reads them (UAT 2026-12-12: a title and a one-line evidence were not enough)
    note: str = ""
    replies: tuple[str, ...] = ()


class SecretLocation(_Data):
    """Where GitLab Secret Detection found a secret — never the value."""

    rule: str
    file: str
    line: int | None
    commit: str | None


# ── step 1: filter and compress (redesign, plan R1) ─────────────────────────

NoiseReason = Literal["ignored", "lockfile", "build_output", "generated", "minified", "binary", "snapshot"]
Shown = Literal["diff", "map_only", "renamed", "deleted", "whitespace_only"]


class FilteredFile(_Data):
    """A changed file the model never sees, and why."""

    path: str
    reason: NoiseReason


class CompressedHunk(_Data):
    number: int  # 1-based within its file; triage and `git_diff` refer to hunks by it
    text: str  # rendered (design §4.3 step 1 format), redacted
    first_changed_line: int | None  # new side; None for a hunk that only removes


class FileSummary(_Data):
    """One changed file of the change map."""

    path: str
    old_path: str | None
    change: ChangeName
    added_lines: int
    removed_lines: int
    language: str  # "" when unknown
    test: bool
    functions: tuple[str, ...]  # what the hunks' headers name, in order, without repeats
    shown: Shown  # what the compressed diff holds for it
    note: str = ""  # e.g. "100 % similar", "diff of 3 200 lines not shown (limit 1 500)"
    hunks: tuple[CompressedHunk, ...] = ()


class CompressedChange(_Data):
    """Step 1's output: every changed file in the map, the noise named, the rest compressed."""

    files: tuple[FileSummary, ...]
    filtered: tuple[FilteredFile, ...]


class PreparedReview(_Data):
    kind: Literal["full", "re_review", "repeat"]
    head_sha: str
    base_sha: str  # start of the review range
    merge_base: str
    target_sha: str
    changed_files: tuple[ChangedFileData, ...]  # in the review range, without ignored paths
    ignored_files: tuple[str, ...]
    # a re-review: files changed since the last review only because the target branch was merged in — not
    # part of the MR's own diff, so not reviewed
    from_target: tuple[str, ...] = ()
    # files the last review left unread (partial): in changed_files with their whole MR diff, merge_base..head
    carried: tuple[str, ...] = ()
    open_findings: tuple[OpenFinding, ...]
    secrets: tuple[SecretLocation, ...]
    secret_detection_ran: bool
    repository_map: str  # directories to depth 3 and build manifests, for the scope step

    @property
    def changed_paths(self) -> frozenset[str]:
        return frozenset(f.path for f in self.changed_files)

    def base_of(self, path: str) -> str:
        """Where a file's reviewed diff starts: the merge base for a file carried from a partial review,
        else the review range's start."""
        return self.merge_base if path in self.carried else self.base_sha


# ── step 1: scope ────────────────────────────────────────────────────────────


class AffectedSubmission(_Data):
    component: Text = Field(max_length=100, description="Component name.")
    reason: Text = Field(max_length=500, description="Why the MR can affect it.")
    paths: list[CleanPath] = Field(
        default_factory=list,
        max_length=50,
        description="Glob patterns of its files, e.g. services/api/**; may be empty for a component "
        "of the map.",
    )


class ExcludedSubmission(_Data):
    component: Text = Field(max_length=100, description="Component name.")
    reason: Text = Field(max_length=500, description="Why the MR cannot affect it.")


class ScopeSubmission(_Data):
    affected: list[AffectedSubmission] = Field(max_length=50, description="Components the MR can affect.")
    excluded: list[ExcludedSubmission] = Field(max_length=50, description="Components the MR cannot affect.")


class ComponentData(_Data):
    component: str
    reason: str
    paths: tuple[str, ...]


class ExcludedData(_Data):
    component: str
    reason: str


class ScopeResult(_Data):
    affected: tuple[ComponentData, ...]
    excluded: tuple[ExcludedData, ...]
    changed_files: tuple[str, ...]
    usage: UsageData = UsageData()

    def scope(self) -> Scope:
        return Scope(
            affected=tuple(
                AffectedComponent(component=c.component, reason=c.reason, paths=c.paths)
                for c in self.affected
                if c.paths
            ),
            excluded=tuple(ExcludedComponent(component=c.component, reason=c.reason) for c in self.excluded),
            changed_files=frozenset(self.changed_files),
        )

    def component_of(self, path: str) -> str | None:
        from pathlib import PurePosixPath

        candidate = PurePosixPath(path)
        for component in self.affected:
            if any(candidate.full_match(pattern) for pattern in component.paths):
                return component.component
        return None


# ── step 2: plan ─────────────────────────────────────────────────────────────


# ── step 2: triage (redesign, plan R3) ────────────────────────────────────────

RiskName = Literal["security", "correctness", "other"]
NeedName = Literal["definition", "callers", "outline", "lines"]
RISK_ORDER: dict[str, int] = {"security": 0, "correctness": 1, "other": 2}


class FocusSubmission(_Data):
    file: CleanPath = Field(description="A changed file, as the change map names it.")
    hunks: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=list,
        max_length=200,
        description="Its hunks to read closely, by number (@@ n); empty: all of them.",
    )
    risk: RiskName = Field(description="security, correctness or other; the riskiest are reviewed first.")
    why: Text = Field(max_length=300, description="What needs close reading, in one line.")


class ContextSubmission(_Data):
    need: NeedName = Field(
        description="definition or callers of a symbol; the outline of a file; or lines of a file."
    )
    symbol: str | None = Field(default=None, max_length=200, description="For definition and callers.")
    file: CleanPath | None = Field(default=None, description="For outline and lines.")
    from_line: int | None = Field(default=None, ge=1, description="For lines.")
    to_line: int | None = Field(default=None, ge=1, description="For lines.")
    why: Text = Field(max_length=300, description="Which change needs it.")

    @model_validator(mode="after")
    def _complete(self) -> ContextSubmission:
        if self.need in ("definition", "callers") and not (self.symbol or "").strip():
            raise ValueError(f"{self.need} needs a symbol")
        if self.need in ("outline", "lines") and self.file is None:
            raise ValueError(f"{self.need} needs a file")
        if self.need == "lines" and (
            self.from_line is None or self.to_line is None or self.to_line < self.from_line
        ):
            raise ValueError("lines needs from_line and to_line, from_line first")
        return self


class TrivialSubmission(_Data):
    file: Text = Field(max_length=300, description="A changed file, or a glob such as docs/**.")
    why: Text = Field(max_length=300, description="Why it needs no close reading.")


class TriageSubmission(_Data):
    affected: list[AffectedSubmission] = Field(max_length=50, description="Components the MR can affect.")
    excluded: list[ExcludedSubmission] = Field(max_length=50, description="Components the MR cannot affect.")
    focus: list[FocusSubmission] = Field(max_length=500, description="Changes to read closely.")
    context: list[ContextSubmission] = Field(max_length=30, description="Code needed to judge the focus.")
    trivial: list[TrivialSubmission] = Field(max_length=500, description="Files without behaviour change.")
    summary: Text = Field(max_length=1_000, description="What the MR does, in two or three sentences.")


class FocusData(_Data):
    file: str
    hunks: tuple[int, ...]  # all of the file's hunks when the model named none
    risk: RiskName
    why: str


class ContextRequest(_Data):
    need: NeedName
    symbol: str | None = None
    file: str | None = None
    from_line: int | None = None
    to_line: int | None = None
    why: str = ""


class TrivialData(_Data):
    file: str
    why: str


class TriageResult(_Data):
    """Step 2's output, checked by code: every changed file is in focus or trivial."""

    scope: ScopeResult
    focus: tuple[FocusData, ...]  # security first, then correctness, then the rest; the model's order within
    context: tuple[ContextRequest, ...]
    trivial: tuple[TrivialData, ...]
    summary: str
    corrections: tuple[str, ...] = ()  # what code changed in the model's answer, and why
    usage: UsageData = UsageData()


# ── step 3: gather context (redesign, plan R3) ───────────────────────────────

ContextKind = Literal["function", "definition", "callers", "outline", "lines", "finding"]


class ContextItem(_Data):
    kind: ContextKind
    file: str
    title: str  # what it is and why it is here, e.g. "def save_batch(rows, conn): around hunk 2"
    text: str  # numbered lines of code (or an outline), redacted


class GatheredContext(_Data):
    """Step 3's output: what triage asked for, fetched by code, capped and without repeats."""

    items: tuple[ContextItem, ...]
    notes: tuple[str, ...] = ()  # requests that found nothing, were refused or were cut
    # a re-review: each open finding with the MR's change around it (or the code at the head)
    findings: tuple[ContextItem, ...] = ()


class TokenEstimate(_Data):
    input_tokens: int
    output_tokens: int


# ── steps 3 and 4: candidates ────────────────────────────────────────────────


def _brief_required(schema: dict[str, Any]) -> None:
    # Listed as required so models write it; one that leaves it out still parses: the summary note then
    # takes the start of the explanation (domain.findings.brief_of).
    schema.setdefault("required", []).append("brief")


class CandidateSubmission(_Data):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_extra=_brief_required)

    severity: SeverityName = Field(description="critical, high, medium or low — see the severity rules.")
    category: Text = Field(max_length=64, description="e.g. security, correctness, api-compatibility.")
    file: CleanPath = Field(description="Repository-relative path of the file the problem is in.")
    line: int | None = Field(default=None, ge=1, description="Line of the problem, as the diff shows it.")
    side: Literal["new", "old"] = Field(
        default="new", description="new: line in the changed file; old: removed line."
    )
    title: Text = Field(max_length=200, description="One line naming the problem.")
    explanation_md: Text = Field(max_length=4000, description="Why it is a problem and what can go wrong.")
    brief: str = Field(
        default="",
        max_length=BRIEF_CHARS,
        description="Two or three plain sentences for the summary note, readable without the code: what is "
        "wrong and what it can cause.",
    )
    evidence: Annotated[str, AfterValidator(_evidence)] = Field(
        max_length=2000, description="The exact code that shows the problem, copied from the diff or file."
    )
    suggestion: str | None = Field(default=None, max_length=4000, description="Code or steps that fix it.")
    rule_id: str | None = Field(
        default=None, max_length=100, description="The project rule it breaks, if any."
    )
    component: str | None = Field(default=None, max_length=100, description="Component of the file.")


class FindingData(_Data):
    """A candidate or confirmed finding, serialisable; ``finding()`` gives the domain object."""

    id: str
    severity: SeverityName
    category: str
    component: str | None
    file: str
    line: int | None
    side: Literal["new", "old"]
    title: str
    explanation_md: str
    evidence: str
    suggestion: str | None
    rule_id: str | None
    source: str  # "batch 3", "cross-component", "secret detection"
    brief: str = ""  # the model's 2-3 sentences for the summary note; "" when it wrote none
    commit: str | None = None  # the commit whose code it is about: set by verify, or the scanner's commit

    @classmethod
    def of(cls, finding: Finding, source: str, brief: str = "") -> FindingData:
        return cls(
            brief=brief,
            id=finding.id,
            severity=finding.severity.value,
            category=finding.category,
            component=finding.component,
            file=finding.file,
            line=finding.line,
            side=finding.side.value,
            title=finding.title,
            explanation_md=finding.explanation_md,
            evidence=finding.evidence,
            suggestion=finding.suggestion,
            rule_id=finding.rule_id,
            source=source,
        )

    @classmethod
    def from_submission(cls, item: CandidateSubmission, source: str) -> FindingData:
        finding = Finding.create(
            severity=Severity(item.severity),
            category=item.category.strip(),
            component=item.component.strip() if item.component and item.component.strip() else None,
            file=item.file,
            line=item.line,
            side=Side(item.side),
            title=item.title.strip(),
            explanation_md=item.explanation_md.strip(),
            evidence=item.evidence,
            suggestion=item.suggestion if item.suggestion and item.suggestion.strip() else None,
            rule_id=item.rule_id.strip() if item.rule_id and item.rule_id.strip() else None,
        )
        return cls.of(finding, source, " ".join(item.brief.split()))

    def finding(self) -> Finding:
        return Finding(
            id=FindingId(self.id),
            severity=Severity(self.severity),
            category=self.category,
            component=self.component,
            file=self.file,
            line=self.line,
            side=Side(self.side),
            title=self.title,
            explanation_md=self.explanation_md,
            evidence=self.evidence,
            suggestion=self.suggestion,
            rule_id=self.rule_id,
        )

    def with_severity(self, severity: SeverityName) -> FindingData:
        return self.model_copy(update={"severity": severity})


# ── child agents: investigate (redesign, plan R5) ─────────────────────────────

ANSWER_CHARS = 600
QUOTE_LINES = 3


def _quote(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be empty")
    if len(value.splitlines()) > QUOTE_LINES:
        raise ValueError(f"must be at most {QUOTE_LINES} lines")
    return value


class EvidenceSubmission(_Data):
    file: CleanPath = Field(description="The file the quote is from.")
    lines: list[Annotated[int, Field(ge=1)]] = Field(
        min_length=2, max_length=2, description="First and last line of the quote, at the head commit."
    )
    quote: Annotated[str, AfterValidator(_quote)] = Field(
        max_length=600, description="The code, copied exactly; at most 3 lines."
    )


class AnswerSubmission(_Data):
    answer: Text = Field(max_length=ANSWER_CHARS, description="The answer, in a few sentences.")
    status: Literal["answered", "partly", "unknown"] = Field(
        description="answered; partly (only part of it); unknown (the code does not tell)."
    )
    evidence: list[EvidenceSubmission] = Field(max_length=5, description="Quotes that show it; may be empty.")


class EvidenceData(_Data):
    file: str
    first_line: int
    last_line: int
    quote: str


class InvestigationData(_Data):
    """One child agent's question and answer (design §4.3, D5); listed in the summary note."""

    number: int
    question: str
    answer: str
    status: Literal["answered", "partly", "unknown"]
    evidence: tuple[EvidenceData, ...] = ()
    unverified: bool = False  # a quote was not found in the code and was removed
    usage: UsageData = UsageData()
    calls: int = 0


# ── step 4: review — one agent, the whole MR (redesign, plan R4) ─────────────


class ReviewSubmission(_Data):
    findings: list[CandidateSubmission] = Field(
        max_length=50, description="The problems found; may be empty."
    )


class ReviewResult(_Data):
    candidates: tuple[FindingData, ...]
    first_message_tokens: int  # what the review's first message weighs (characters ÷ 4)
    not_read: tuple[str, ...] = ()  # focus files left out because the MR is too large to read whole (D2)
    usage: UsageData = UsageData()  # the review's conversation and its child agents
    calls: int = 0
    investigations: tuple[InvestigationData, ...] = ()  # the child agents' questions and answers (plan R5)
    forced_by: str | None = None  # told to submit early: input_tokens | output_tokens | time | turns


# ── step 5: verify and recheck ───────────────────────────────────────────────


class ItemVerdict(_Data):
    id: Text = Field(
        max_length=20, description="The new finding's or Secret Detection match's label, e.g. C1, S1."
    )
    verdict: Literal["confirmed", "rejected"] = Field(
        description="confirmed only if the code supports the finding; for a match (S1...), confirmed when "
        "the hidden value is a real secret."
    )
    severity: SeverityName = Field(description="The severity it deserves; never higher than reported.")
    reason: Text = Field(max_length=1000, description="Why, in one or two sentences.")


class ItemRecheck(_Data):
    id: Text = Field(max_length=20, description="The earlier finding's label, e.g. O1.")
    status: Literal["still_present", "fixed", "obsolete"] = Field(
        description="still_present: the problem is in the code at the head; fixed: the code was changed "
        "so it is gone; obsolete: the code it was about was removed."
    )
    line: int | None = Field(default=None, ge=1, description="Its line at the head, when still present.")
    reason: Text = Field(max_length=1000, description="Why, in one or two sentences.")


class VerdictsSubmission(_Data):
    verdicts: list[ItemVerdict] = Field(
        max_length=100,
        description="One per new finding (C1, C2, ...) and per Secret Detection match (S1, ...).",
    )
    rechecks: list[ItemRecheck] = Field(max_length=100, description="One per earlier finding (O1, O2, ...).")


class Rejection(_Data):
    id: str
    reason: str  # "outside the review range", "already reported", or the verifier's reason


class Recheck(_Data):
    id: str
    # placeholder: a secret-detection finding the verifier judged no real secret (by reasoning, value hidden)
    status: Literal["still_present", "fixed", "obsolete", "placeholder"]
    line: int | None
    reason: str


class VerifyResult(_Data):
    confirmed: tuple[FindingData, ...]
    rejected: tuple[Rejection, ...]
    rechecked: tuple[Recheck, ...]
    usage: UsageData = UsageData()
    unverified: tuple[str, ...] = ()  # candidates left out: the review's limit was reached before their check
    unrechecked: tuple[str, ...] = ()  # open findings kept open without a recheck, for the same reason
    placeholders: int = 0  # Secret Detection's matches the verifier judged no real secret: not raised


# ── the whole engine ─────────────────────────────────────────────────────────


class PartialReview(_Data):
    """Why and where a review stopped early (design §4.4, §6.1: verdict partial)."""

    step: str  # the step that reached the limit
    limit: str  # input_tokens | output_tokens | time | size (too large to read whole, D2)
    not_reviewed: tuple[str, ...]  # files not read closely: the MR was too large to read whole (D2)
    unverified: int  # candidates left out unverified


class ExpansionData(_Data):
    """A request to read beyond the scope (design §4.3): listed in the summary note, granted or not."""

    path: str
    reason: str
    allowed: bool


# ── people's reasons for resolving a thread (steps/replies.py) ─────────────


class ItemJudgment(_Data):
    id: Text = Field(max_length=20, description="The thread's label, e.g. R1.")
    verdict: Literal["valid", "invalid", "no_claim"] = Field(
        description="valid: the reason shows the finding needs no fix (not a real problem, already handled, "
        "or an accepted trade-off the team's rules allow); invalid: the problem stands; no_claim: the "
        "replies do not say the finding needs no fix (a question, a promise to fix it)."
    )
    reason: Text = Field(
        max_length=800, description="Why, in one or two sentences, for the people in the thread."
    )


class JudgmentsSubmission(_Data):
    judgments: list[ItemJudgment] = Field(max_length=100, description="One per thread (R1, R2, ...).")


class ReplyJudgment(_Data):
    """What the reviewer decided about a thread a person resolved, or replied in (user decision
    2026-12-12)."""

    id: str  # the finding
    # no_reason: resolved without a reply; no_claim: an open thread's reply gives no reason (no answer)
    outcome: Literal["accepted", "disputed", "no_reason", "no_claim"]
    reason: str = ""


class RepliesResult(_Data):
    judgments: tuple[ReplyJudgment, ...] = ()
    usage: UsageData = UsageData()
    calls: int = 0


class EngineResult(_Data):
    prepared: PreparedReview
    scope: ScopeResult | None  # None: recheck only
    verify: VerifyResult
    usage: UsageData
    partial: PartialReview | None = None
    expansions: tuple[ExpansionData, ...] = ()
    triage: TriageResult | None = None  # the redesigned engine (plan R4)
    review: ReviewResult | None = None
    investigations: tuple[InvestigationData, ...] = ()  # child agents (plan R5)
    filtered: tuple[FilteredFile, ...] = ()  # step 1's noise and the project's ignored files (summary note)
    replies: RepliesResult = RepliesResult()  # people's reasons for resolving threads, judged
    unread: tuple[str, ...] = ()  # files this review could not read closely: the next review reads them
