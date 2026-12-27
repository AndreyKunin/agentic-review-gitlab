"""Gate vocabulary (design §3.5, §5.3), hidden markers (§3.6) and the summary-note state block (§4.5).

The state block is a hidden HTML comment in the reviewer's summary note. It is Tier 1's only memory between
pipelines: the gate state, the last reviewed commit, and every finding the MR has seen. The threads remain
the final authority — a block that is missing or unreadable is rebuilt from them (plan step 9). Only the
reviewer's own summary note may be trusted as the source of a block; checking the note's author is the
caller's job.
"""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from ai_review.domain.findings import BRIEF_CHARS, FindingState, Severity, require_line, require_text
from ai_review.domain.fingerprints import FINGERPRINT_HEX_LENGTH, FindingId, check_evidence, fingerprint
from ai_review.domain.scope import is_clean_repository_path
from ai_review.domain.signing import Purpose, Signer


class GateState(StrEnum):
    """What the next pipeline of an MR does (design §3.5)."""

    NONE = "none"  # never gate-checked
    BLOCKED = "blocked"
    CLEAR = "clear"


class GateOutcome(StrEnum):
    """Result of a gate check (design §5.3); the CI job exits with ``exit_code`` (design §5.5)."""

    PASS = "pass"
    BLOCK = "block"
    ERROR = "error"

    @property
    def exit_code(self) -> int:
        return {GateOutcome.PASS: 0, GateOutcome.BLOCK: 1, GateOutcome.ERROR: 2}[self]


class GateDecision(StrEnum):
    """Why a gate check did what it did (design §5.3; ``gate_checks.decision`` in design §4.8)."""

    FORK = "fork"
    DISABLED = "disabled"
    SUPERSEDED = "superseded"
    FULL_REVIEW = "full_review"
    RE_REVIEW = "re_review"
    # decided before 2026-12-13 only; kept so the service still reads the gate checks it recorded then
    NOT_NEEDED = "not_needed"
    DRAFT = "draft"
    SKIPPED = "skipped"
    REUSED = "reused"


# ── hidden markers ───────────────────────────────────────────────────────────

SUMMARY_MARKER = "<!-- ai-review:summary -->"

_FINDING_MARKER = re.compile(rf"<!-- ai-review:finding (F-[0-9a-f]{{{FINGERPRINT_HEX_LENGTH}}}) -->")


def finding_marker(finding_id: FindingId) -> str:
    """The hidden marker the reviewer puts in the first note of a finding's thread."""
    return f"<!-- ai-review:finding {finding_id} -->"


def find_finding_markers(text: str) -> list[FindingId]:
    """Finding ids marked in a note body, in order. Malformed markers are ignored."""
    return [FindingId(match) for match in _FINDING_MARKER.findall(text)]


# ── state ────────────────────────────────────────────────────────────────────

_SHA = re.compile(r"[0-9a-f]{7,64}")


def is_sha(value: str) -> bool:
    """A commit SHA as the state block keeps it: 7-64 lowercase hex characters."""
    return bool(_SHA.fullmatch(value))


def _require_sha(value: str | None, name: str) -> None:
    if value is not None and not _SHA.fullmatch(value):
        raise ValueError(f"{name} must be 7-64 lowercase hex characters")


@dataclass(frozen=True, kw_only=True)
class TrackedFinding:
    """What the state block remembers about one finding: enough to recheck it and list it in the summary."""

    severity: Severity
    state: FindingState
    file: str
    line: int | None
    title: str
    key: str  # rule_id, or the category when there is none
    evidence: str
    has_thread: bool  # False: shown only in the summary table (design §3.6)
    state_changed_sha: str | None  # commit where it was fixed, became obsolete or reappeared
    brief: str = ""  # 2-3 sentences under the summary table; "" for findings posted before it existed
    # the commit whose code it was raised on — the review's head, or the commit a scanner names — so a recheck
    # reads that code even when the head has not changed (UAT 2026-12-13); None for findings from before
    found_sha: str | None = None
    # Tier 3 (design §4.13): the GitLab user ids of who raised the finding and who last changed its state;
    # None in Tiers 1 and 2, and in blocks written before
    raised_by: int | None = None
    changed_by: int | None = None

    def __post_init__(self) -> None:
        if not is_clean_repository_path(self.file):
            raise ValueError("file path is not a clean repository path")
        if len(self.brief) > BRIEF_CHARS or "\n" in self.brief:
            raise ValueError(f"brief must be one line of at most {BRIEF_CHARS} characters")
        require_line(self.line)
        require_text(self.title, "title")
        require_text(self.key, "key")
        check_evidence(self.evidence)
        _require_sha(self.state_changed_sha, "state_changed_sha")
        _require_sha(self.found_sha, "found_sha")
        for user_id in (self.raised_by, self.changed_by):
            if user_id is not None and (type(user_id) is not int or user_id < 1):
                raise ValueError("raised_by and changed_by are GitLab user ids")
        if self.state is FindingState.ACCEPTED and not self.has_thread:
            raise ValueError("only a finding with a thread can be accepted (by resolving or deleting it)")


@dataclass(frozen=True, kw_only=True)
class ReviewState:
    """The state an MR carries between pipelines (design §4.5)."""

    gate: GateState
    gate_sha: str | None  # commit of the deciding gate check; None while the gate is NONE
    last_reviewed_sha: str | None
    findings: Mapping[FindingId, TrackedFinding]
    # files a partial review could not read closely (too large to read whole, or stopped before the review):
    # the next review reads their whole MR diff (user decision 2026-12-09)
    unread: tuple[str, ...] = ()
    # where the last review's diff began: a review of an already reviewed commit reviews that range again
    # (user decision 2026-12-12); None in states written before
    last_reviewed_base: str | None = None

    def __post_init__(self) -> None:
        if (self.gate is GateState.NONE) != (self.gate_sha is None):
            raise ValueError("gate_sha is set exactly when the gate is blocked or clear")
        if len(self.unread) > MAX_UNREAD:
            raise ValueError(f"unread lists more than {MAX_UNREAD} files")
        if any(not is_clean_repository_path(p) for p in self.unread) or len(set(self.unread)) != len(
            self.unread
        ):
            raise ValueError("unread holds a path that is not a clean repository path, or one twice")
        _require_sha(self.gate_sha, "gate_sha")
        _require_sha(self.last_reviewed_sha, "last_reviewed_sha")
        _require_sha(self.last_reviewed_base, "last_reviewed_base")
        for finding_id, finding in self.findings.items():
            if finding_id != fingerprint(finding.file, finding.key, finding.evidence):
                raise ValueError(f"finding id {finding_id} does not match its file, key and evidence")
        object.__setattr__(self, "findings", MappingProxyType(dict(self.findings)))

    @classmethod
    def empty(cls) -> ReviewState:
        """An MR the reviewer has not seen yet."""
        return cls(gate=GateState.NONE, gate_sha=None, last_reviewed_sha=None, findings={})


# ── state block ──────────────────────────────────────────────────────────────

STATE_BLOCK_VERSION = 1

_BLOCK_PREFIX = "<!-- ai-review:state "
_BLOCK_SUFFIX = " -->"
_BLOCK = re.compile(re.escape(_BLOCK_PREFIX) + r"(.*?)" + re.escape(_BLOCK_SUFFIX), re.DOTALL)

_TOP_KEYS = frozenset({"v", "gate", "gate_sha", "last_reviewed_sha", "findings"})
# written only when there is some (a known base, unread files): older readers know no more
_OPTIONAL_TOP_KEYS = frozenset({"unread", "last_reviewed_base"})
MAX_UNREAD = 2000  # files a state block lists as unread
_FINDING_KEYS = frozenset(
    {"severity", "state", "file", "line", "title", "key", "evidence", "thread", "state_changed_sha"}
)
# written only when there is one (state block and details)
_OPTIONAL_FINDING_KEYS = frozenset({"brief", "found_sha"})
# Tier 3 only (design §4.13); never in a thread's details
_OPTIONAL_BLOCK_FINDING_KEYS = frozenset({"raised_by", "changed_by"})


@dataclass(frozen=True)
class StateBlockFound:
    state: ReviewState


@dataclass(frozen=True)
class StateBlockMissing:
    pass


@dataclass(frozen=True)
class StateBlockUnreadable:
    reason: str  # names the problem, never the note's content


type StateBlockResult = StateBlockFound | StateBlockMissing | StateBlockUnreadable


def encode_state_block(state: ReviewState) -> str:
    """The hidden comment for the summary note: one line, deterministic, safe inside ``<!-- -->``."""
    payload: dict[str, Any] = {
        "v": STATE_BLOCK_VERSION,
        "gate": state.gate.value,
        "gate_sha": state.gate_sha,
        "last_reviewed_sha": state.last_reviewed_sha,
        "findings": {
            finding_id: {
                "severity": f.severity.value,
                "state": f.state.value,
                "file": f.file,
                "line": f.line,
                "title": f.title,
                "key": f.key,
                "evidence": f.evidence,
                "thread": f.has_thread,
                "state_changed_sha": f.state_changed_sha,
            }
            | ({"brief": f.brief} if f.brief else {})
            | ({"found_sha": f.found_sha} if f.found_sha else {})
            | ({"raised_by": f.raised_by} if f.raised_by is not None else {})
            | ({"changed_by": f.changed_by} if f.changed_by is not None else {})
            for finding_id, f in sorted(state.findings.items())
        },
    }
    if state.unread:
        payload["unread"] = list(state.unread)
    if state.last_reviewed_base is not None:
        payload["last_reviewed_base"] = state.last_reviewed_base
    text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    # No '>' may appear inside the comment, or text such as '-->' in a title would end it early.
    # '<' and '>' only occur inside JSON strings here, where \u escapes are equivalent.
    text = text.replace("<", "\\u003c").replace(">", "\\u003e")
    return f"{_BLOCK_PREFIX}{text}{_BLOCK_SUFFIX}"


class _Invalid(Exception):
    """A field of the block is wrong; the message names the field, never its value."""


def decode_state_block(text: str) -> StateBlockResult:
    """Read the state block from a note body: found, missing, or unreadable (never half-read)."""
    blocks = _BLOCK.findall(text)
    if not blocks:
        return StateBlockMissing()
    if len(blocks) > 1:
        return StateBlockUnreadable(reason="the note contains more than one state block")
    try:
        payload = json.loads(blocks[0])
    except ValueError, RecursionError:
        return StateBlockUnreadable(reason="the state block is not valid JSON")
    try:
        return StateBlockFound(state=_parse_state(payload))
    except _Invalid as error:
        return StateBlockUnreadable(reason=str(error))


def _parse_state(payload: Any) -> ReviewState:
    if not isinstance(payload, dict):
        raise _Invalid("the state block is not a JSON object")
    version = payload.get("v")
    if type(version) is not int or version != STATE_BLOCK_VERSION:
        raise _Invalid(f"the state block version is missing or not {STATE_BLOCK_VERSION}")
    if not _TOP_KEYS <= set(payload) <= _TOP_KEYS | _OPTIONAL_TOP_KEYS:
        raise _Invalid("the state block has missing or unknown keys")
    unread = payload.get("unread", [])
    if not isinstance(unread, list) or not all(isinstance(p, str) for p in unread):
        raise _Invalid("unread: not a list of paths")
    findings_payload = payload["findings"]
    if not isinstance(findings_payload, dict):
        raise _Invalid("findings: not a JSON object")
    findings = {
        _parse_id(finding_id): _parse_finding(item, finding_id)
        for finding_id, item in findings_payload.items()
    }
    try:
        return ReviewState(
            gate=_enum(GateState, payload["gate"], "gate"),
            gate_sha=_optional_str(payload["gate_sha"], "gate_sha"),
            last_reviewed_sha=_optional_str(payload["last_reviewed_sha"], "last_reviewed_sha"),
            findings=findings,
            unread=tuple(unread),
            last_reviewed_base=_optional_str(payload.get("last_reviewed_base"), "last_reviewed_base"),
        )
    except ValueError as error:
        raise _Invalid(f"inconsistent state: {_field_of(error)}") from None


def _parse_id(text: str) -> FindingId:
    if not re.fullmatch(rf"F-[0-9a-f]{{{FINGERPRINT_HEX_LENGTH}}}", text):
        raise _Invalid("findings: a key is not a finding id")
    return FindingId(text)


def _parse_finding(item: Any, finding_id: str) -> TrackedFinding:
    where = f"findings.{finding_id}"
    optional = _OPTIONAL_FINDING_KEYS | _OPTIONAL_BLOCK_FINDING_KEYS
    if not isinstance(item, dict) or not _FINDING_KEYS <= set(item) <= _FINDING_KEYS | optional:
        raise _Invalid(f"{where}: not an object with the expected keys")
    line = item["line"]
    if line is not None and type(line) is not int:
        raise _Invalid(f"{where}.line: not an integer")
    for name in ("raised_by", "changed_by"):
        if name in item and type(item[name]) is not int:
            raise _Invalid(f"{where}.{name}: not an integer")
    if type(item["thread"]) is not bool:
        raise _Invalid(f"{where}.thread: not a boolean")
    try:
        return TrackedFinding(
            severity=_enum(Severity, item["severity"], f"{where}.severity"),
            state=_enum(FindingState, item["state"], f"{where}.state"),
            file=_str(item["file"], f"{where}.file"),
            line=line,
            title=_str(item["title"], f"{where}.title"),
            key=_str(item["key"], f"{where}.key"),
            evidence=_str(item["evidence"], f"{where}.evidence"),
            has_thread=item["thread"],
            state_changed_sha=_optional_str(item["state_changed_sha"], f"{where}.state_changed_sha"),
            brief=_str(item.get("brief", ""), f"{where}.brief"),
            found_sha=_optional_str(item.get("found_sha"), f"{where}.found_sha"),
            raised_by=item.get("raised_by"),
            changed_by=item.get("changed_by"),
        )
    except ValueError as error:
        raise _Invalid(f"{where}: {_field_of(error)}") from None


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise _Invalid(f"{where}: not a string")
    return value


def _optional_str(value: Any, where: str) -> str | None:
    return None if value is None else _str(value, where)


def _enum[E: StrEnum](enum: type[E], value: Any, where: str) -> E:
    if not isinstance(value, str):
        raise _Invalid(f"{where}: not a string")
    try:
        return enum(value)
    except ValueError:
        raise _Invalid(f"{where}: not one of the allowed values") from None


def _field_of(error: ValueError) -> str:
    # Validation messages above name fields and rules; the few that quote a value are not passed on.
    message = str(error)
    return message if "'" not in message and '"' not in message else "invalid value"


# ── finding details in a thread, and rebuilding the state from threads ───────

_DETAILS_PREFIX = "<!-- ai-review:details "
_DETAILS = re.compile(re.escape(_DETAILS_PREFIX) + r"(.*?)" + re.escape(_BLOCK_SUFFIX), re.DOTALL)
_DETAIL_KEYS = frozenset({"v", "severity", "file", "line", "title", "key", "evidence"})


def encode_finding_details(finding: TrackedFinding) -> str:
    """Hidden comment in a thread's first note: what the state block keeps about the finding.

    It lets a lost or unreadable state block be rebuilt from the threads (design §4.5). Escaped like the
    state block, so no text in it can end the comment early.
    """
    payload: dict[str, Any] = {
        "v": STATE_BLOCK_VERSION,
        "severity": finding.severity.value,
        "file": finding.file,
        "line": finding.line,
        "title": finding.title,
        "key": finding.key,
        "evidence": finding.evidence,
    }
    if finding.brief:
        payload["brief"] = finding.brief
    if finding.found_sha:
        payload["found_sha"] = finding.found_sha
    text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    text = text.replace("<", "\\u003c").replace(">", "\\u003e")
    return f"{_DETAILS_PREFIX}{text}{_BLOCK_SUFFIX}"


def decode_finding_details(text: str, finding_id: FindingId, state: FindingState) -> TrackedFinding | None:
    """The finding a thread's first note describes, in ``state``; None if the details are missing or wrong."""
    blocks = _DETAILS.findall(text)
    if len(blocks) != 1:
        return None
    try:
        item = json.loads(blocks[0])
    except ValueError, RecursionError:
        return None
    if (
        not isinstance(item, dict)
        or not _DETAIL_KEYS <= set(item) <= _DETAIL_KEYS | _OPTIONAL_FINDING_KEYS
        or item["v"] != STATE_BLOCK_VERSION
    ):
        return None
    line = item["line"]
    if line is not None and type(line) is not int:
        return None
    try:
        tracked = TrackedFinding(
            severity=_enum(Severity, item["severity"], "severity"),
            state=state,
            file=_str(item["file"], "file"),
            line=line,
            title=_str(item["title"], "title"),
            key=_str(item["key"], "key"),
            evidence=_str(item["evidence"], "evidence"),
            has_thread=True,
            state_changed_sha=None,
            brief=_str(item.get("brief", ""), "brief"),
            found_sha=_optional_str(item.get("found_sha"), "found_sha"),
        )
    except _Invalid, ValueError:
        return None
    if fingerprint(tracked.file, tracked.key, tracked.evidence) != finding_id:
        return None
    return tracked


# The reviewer's reply accepting a person's reason. GitLab unresolves a thread when a reply without "resolve"
# is published, so that reply resolves the thread again and GitLab names the bot as the resolver; the marker
# tells such a thread from one resolved as fixed (2026-12-10).
ACCEPTED_MARKER = "<!-- ai-review:accepted -->"


@dataclass(frozen=True)
class ThreadFacts:
    """What the MR shows about one of the reviewer's threads (from the GitLab client's BotThread)."""

    finding_id: FindingId
    body: str  # the first note
    resolved: bool
    resolved_by_bot: bool
    accepted: bool = False  # the reviewer accepted a person's reason in it (ACCEPTED_MARKER)


def rebuild_state(threads: Iterable[ThreadFacts]) -> ReviewState:
    """A state from the threads alone, when the block is missing or unreadable (design §4.5).

    An unresolved thread is open; one the reviewer resolved was fixed — unless it accepted a person's reason
    there; one a person resolved was accepted. The
    gate is *none* and there is no last reviewed commit, so the next review is a full one. Threads without
    readable details are left out: their findings are found again by that full review.
    """
    findings: dict[FindingId, TrackedFinding] = {}
    for thread in threads:
        if not thread.resolved:
            state = FindingState.OPEN
        elif thread.resolved_by_bot and not thread.accepted:
            state = FindingState.FIXED
        else:
            state = FindingState.ACCEPTED
        tracked = decode_finding_details(thread.body, thread.finding_id, state)
        if tracked is not None and thread.finding_id not in findings:
            findings[thread.finding_id] = tracked
    return ReviewState(gate=GateState.NONE, gate_sha=None, last_reviewed_sha=None, findings=findings)


# ── attribution: who asked for a Tier 3 note (design §4.13) ──────────────────


class NoteKind(StrEnum):
    """The kinds of note the service writes; the signature covers the kind, so a marker cannot move to a
    note of another kind."""

    THREAD = "thread"  # a finding's new thread
    REPLY = "reply"  # every reply kind: fixed, obsolete, reappeared, accepted, disputed, asked, ...
    SUMMARY = "summary"


_USERNAME = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]{0,254}")  # GitLab's username characters
_BY = re.compile(r"<!-- ai-review:by (\d{1,19}) (\S{1,255}) (\d{1,19}) ([0-9a-f]{64}) -->")


@dataclass(frozen=True)
class Requester:
    """The person a Tier 3 change was made for, and the MR's version that change produced."""

    user_id: int
    username: str
    version: int

    def __post_init__(self) -> None:
        if type(self.user_id) is not int or self.user_id < 1:
            raise ValueError("user_id is a GitLab user id")
        if not _USERNAME.fullmatch(self.username):
            raise ValueError("username is not a GitLab username")
        if type(self.version) is not int or self.version < 1:
            raise ValueError("version is the version the change produced, 1 or more")


def _signed_parts(kind: NoteKind, finding_id: FindingId | None, by: Requester) -> tuple[str | int, ...]:
    return (kind.value, finding_id or "", by.user_id, by.username, by.version)


def attribution_marker(signer: Signer, kind: NoteKind, finding_id: FindingId | None, by: Requester) -> str:
    """``<!-- ai-review:by <user id> <username> <version> <signature> -->``. The signature, with the label
    ``attribution``, covers the note's kind, the finding's id (none for the summary note), the user's id, the
    username and the version."""
    signature = signer.sign(Purpose.ATTRIBUTION, *_signed_parts(kind, finding_id, by))
    return f"<!-- ai-review:by {by.user_id} {by.username} {by.version} {signature} -->"


def has_attribution_marker(body: str) -> bool:
    return "<!-- ai-review:by " in body


def read_attribution(
    signer: Signer, body: str, kind: NoteKind, finding_id: FindingId | None
) -> Requester | None:
    """The requester of a note with exactly one marker whose signature holds; None otherwise. Trust it only in
    a note that the bot wrote: checking the author is the caller's job."""
    found = _BY.findall(body)
    if len(found) != 1:
        return None
    user_id, username, version, signature = found[0]
    try:
        by = Requester(int(user_id), username, int(version))
    except ValueError:
        return None
    return by if signer.verify(signature, Purpose.ATTRIBUTION, *_signed_parts(kind, finding_id, by)) else None
