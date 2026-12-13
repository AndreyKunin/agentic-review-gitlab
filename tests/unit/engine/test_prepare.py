"""Step 0, prepare: review range, changed files minus ignored ones, open findings, secrets, repository map."""

from pathlib import Path
from typing import Any

import pytest

from ai_review.application.steps.prepare import (
    found_secrets,
    is_ignored,
    open_findings,
    prepare,
    repository_map,
    secret_finding,
)
from ai_review.domain.findings import FindingState, Severity
from ai_review.domain.fingerprints import FindingId, fingerprint
from ai_review.domain.review_state import GateState, ReviewState, TrackedFinding
from ai_review.ports.gitlab import BotThread
from ai_review.ports.tools import AnalyserReport
from tests.support import git_commits
from tests.unit.engine.conftest import workspace


def tracked(
    state: FindingState = FindingState.OPEN, *, has_thread: bool = True, file: str = "services/pipeline/db.py"
) -> TrackedFinding:
    return TrackedFinding(
        severity=Severity.HIGH,
        state=state,
        file=file,
        line=2,
        title="SQL",
        key="security",
        evidence="conn.execute(",
        has_thread=has_thread,
        state_changed_sha=None,
    )


def review_state(last: str | None, findings: dict[str, TrackedFinding] | None = None) -> ReviewState:
    return ReviewState(
        gate=GateState.BLOCKED if last else GateState.NONE,
        gate_sha=last,
        last_reviewed_sha=last,
        findings={FindingId(k): v for k, v in (findings or {}).items()},
    )


def thread(finding: str, resolved: bool = False) -> BotThread:
    return BotThread(
        discussion_id="d" * 40,
        first_note_id=1,
        finding_id=FindingId(finding),
        resolved=resolved,
        resolved_by=None,
        has_position=True,
    )


async def _prepare(repo: Path, head: str = "planted", **options: Any):  # type: ignore[no-untyped-def]
    values: dict[str, Any] = {
        "ignore": (),
        "full": False,
        "state": None,
        "threads": (),
        "secret_report": None,
    } | options
    return await prepare(workspace=workspace(repo, head), **values)


# ── the review range ─────────────────────────────────────────────────────────


async def test_a_first_review_covers_the_whole_mr(repo: Path) -> None:
    prepared = (await _prepare(repo)).review
    assert prepared.kind == "full" and prepared.base_sha == prepared.merge_base
    assert len(prepared.changed_files) == 4 and not prepared.secret_detection_ran


async def test_a_re_review_starts_at_the_last_reviewed_commit(repo: Path) -> None:
    last = git_commits.sha_of(repo, "refs/heads/planted")
    git_commits.commit(repo, "planted", {"services/pipeline/later.py": "x = 1\n"})
    prepared = (await _prepare(repo, state=review_state(last))).review
    assert (prepared.kind, prepared.base_sha) == ("re_review", last)
    assert [f.path for f in prepared.changed_files] == ["services/pipeline/later.py"]


async def test_full_was_asked_for(repo: Path) -> None:
    last = git_commits.sha_of(repo, "refs/heads/main")
    prepared = (await _prepare(repo, state=review_state(last), full=True)).review
    assert prepared.kind == "full"


async def test_a_rerun_without_new_commits_only_rechecks(repo: Path) -> None:
    head = git_commits.sha_of(repo, "refs/heads/planted")
    prepared = (await _prepare(repo, state=review_state(head))).review
    assert (prepared.kind, prepared.base_sha, prepared.changed_files) == ("recheck_only", head, ())


def _reviewed_from(base: str | None, head: str) -> ReviewState:
    s = review_state(head)
    return ReviewState(
        gate=s.gate, gate_sha=s.gate_sha, last_reviewed_sha=head, findings=s.findings, last_reviewed_base=base
    )


async def test_review_now_on_a_reviewed_commit_reviews_the_last_range_again(repo: Path) -> None:
    """UAT 2026-12-12: "review now" without new commits had no diff, so the model rechecked findings blind.
    It reviews the last review's range again (user decision 2026-12-12)."""
    base = git_commits.sha_of(repo, "refs/heads/planted")
    git_commits.commit(repo, "planted", {"services/pipeline/later.py": "x = 1\n"})
    head = git_commits.sha_of(repo, "refs/heads/planted")
    prepared = (await _prepare(repo, state=_reviewed_from(base, head), again=True)).review
    assert (prepared.kind, prepared.base_sha) == ("repeat", base)
    assert [f.path for f in prepared.changed_files] == ["services/pipeline/later.py"]


async def test_review_now_without_a_known_range_reviews_the_whole_mr_again(repo: Path) -> None:
    """A state written before the range was kept: the whole MR diff is the range."""
    head = git_commits.sha_of(repo, "refs/heads/planted")
    prepared = (await _prepare(repo, state=_reviewed_from(None, head), again=True)).review
    assert (prepared.kind, prepared.base_sha) == ("repeat", prepared.merge_base)
    assert len(prepared.changed_files) == 4


async def test_review_now_after_a_range_that_is_gone_reviews_the_whole_mr_again(repo: Path) -> None:
    head = git_commits.sha_of(repo, "refs/heads/planted")
    unrelated = git_commits.sha_of(repo, "refs/heads/small")  # rebased away: not in the head's history
    prepared = (await _prepare(repo, state=_reviewed_from(unrelated, head), again=True)).review
    assert (prepared.kind, prepared.base_sha) == ("repeat", prepared.merge_base)


async def test_a_pipeline_rerun_on_a_reviewed_commit_still_only_rechecks(repo: Path) -> None:
    base = git_commits.sha_of(repo, "refs/heads/main")
    head = git_commits.sha_of(repo, "refs/heads/planted")
    prepared = (await _prepare(repo, state=_reviewed_from(base, head))).review
    assert (prepared.kind, prepared.changed_files) == ("recheck_only", ())


async def test_a_rebased_branch_gets_a_full_review(repo: Path) -> None:
    unrelated = git_commits.sha_of(repo, "refs/heads/small")  # not in planted's history
    prepared = (await _prepare(repo, state=review_state(unrelated))).review
    assert prepared.kind == "full"


async def test_ignored_paths_are_left_out(repo: Path) -> None:
    prepared = (await _prepare(repo, ignore=("**/migrations/**", "*.md"))).review
    assert "services/pipeline/migrations/0002_exports.py" not in prepared.changed_paths
    assert prepared.ignored_files == ("services/pipeline/migrations/0002_exports.py",)
    assert is_ignored("a/b/c.lock", ("**/*.lock",)) and is_ignored("c.lock", ("**/*.lock",))
    assert not is_ignored("a/lock.py", ("**/*.lock",))


# ── open findings ────────────────────────────────────────────────────────────


def test_open_findings_leave_out_what_people_accepted_and_what_was_fixed() -> None:
    cases = {
        "open": tracked(file="a/open.py"),  # thread open
        "resolved": tracked(file="a/resolved.py"),  # thread resolved by a person
        "deleted": tracked(file="a/deleted.py"),  # thread deleted
        "fixed": tracked(FindingState.FIXED, file="a/fixed.py"),
        "row": tracked(has_thread=False, file="a/row.py"),  # summary row only
        "accepted": tracked(FindingState.ACCEPTED, file="a/accepted.py"),
    }
    ids = {name: fingerprint(t.file, t.key, t.evidence) for name, t in cases.items()}
    state = review_state("a" * 40, {ids[name]: t for name, t in cases.items()})
    threads = [
        thread(ids["open"]),
        thread(ids["resolved"], resolved=True),
        thread(ids["accepted"], resolved=True),
    ]
    assert {f.id for f in open_findings(state, threads)} == {ids["open"], ids["row"]}
    assert open_findings(None, threads) == []


def test_an_open_finding_carries_its_note_and_what_people_replied() -> None:
    """The recheck reads them (UAT 2026-12-12): hidden details and the reviewer's own replies left out."""
    from dataclasses import replace

    from ai_review.ports.gitlab import ThreadNote

    finding = tracked(file="a/keys.py")
    finding_id = fingerprint(finding.file, finding.key, finding.evidence)
    posted = replace(
        thread(finding_id),
        body="**Secret in the code**\n\nIt is in the Git history. <!-- ai-review:details x -->",
        replies=(
            ThreadNote(author="dev", body="This is a fake generated test key.", by_bot=False),
            ThreadNote(author="bot", body="↩️ answered", by_bot=True),
            ThreadNote(author="ann", body="<!-- only hidden -->", by_bot=False),
        ),
    )
    raised_on = replace(finding, found_sha="b" * 40)
    (found,) = open_findings(review_state("a" * 40, {finding_id: raised_on}), [posted])
    assert found.found_sha == "b" * 40  # the recheck reads that commit's code (UAT 2026-12-13)
    assert found.note == "**Secret in the code**\n\nIt is in the Git history."
    assert found.replies == ("@dev: This is a fake generated test key.",)
    (summary_only,) = open_findings(
        review_state("a" * 40, {finding_id: replace(finding, has_thread=False)}), []
    )
    assert (summary_only.note, summary_only.replies) == ("", ())


# ── secrets ──────────────────────────────────────────────────────────────────

REPORT_ITEM = {
    "name": "AWS access token",
    "raw_source_code_extract": "AKIAQX4RZ7TW2YB3NM5K",
    "location": {"file": "app/config.py", "start_line": 3, "commit": {"sha": "abcdef1234567890"}},
}


def _report(*items: Any, fmt: str = "gitlab-secret-detection") -> AnalyserReport:
    return AnalyserReport(kind="secret_detection", format=fmt, content={"vulnerabilities": list(items)})


def test_secrets_are_read_from_the_report() -> None:
    (secret,) = found_secrets(_report(REPORT_ITEM))
    assert (secret.rule, secret.file, secret.line, secret.commit) == (
        "AWS access token",
        "app/config.py",
        3,
        "abcdef1234567890",
    )
    assert secret.value.reveal() == "AKIAQX4RZ7TW2YB3NM5K"


@pytest.mark.parametrize(
    "item",
    [
        "not an object",
        {"location": {"file": "../etc/passwd", "start_line": 1}},
        {"location": {"file": "/abs", "start_line": 1}},
        {"location": "nope"},
    ],
)
def test_unusable_report_entries_are_skipped(item: Any) -> None:
    assert found_secrets(_report(item)) == []


def test_odd_but_usable_entries() -> None:
    (secret,) = found_secrets(
        _report(
            {"identifiers": [{"name": "Generic API key"}], "location": {"file": "a.py", "start_line": True}}
        )
    )
    assert (secret.rule, secret.line, secret.commit, secret.value.reveal()) == (
        "Generic API key",
        None,
        None,
        "",
    )
    assert found_secrets(_report(REPORT_ITEM, fmt="gitlab-sast")) == [] and found_secrets(None) == []


def test_a_secret_becomes_a_critical_finding_without_its_value() -> None:
    finding = secret_finding(found_secrets(_report(REPORT_ITEM))[0])
    assert (finding.severity, finding.category, finding.file, finding.line) == (
        "critical",
        "secret",
        "app/config.py",
        3,
    )
    assert finding.evidence == "AWS access token in app/config.py line 3, commit abcdef123456"
    assert "AKIA" not in finding.model_dump_json()
    assert finding.commit == "abcdef1234567890"  # the code is the commit's that added it (UAT 2026-12-13)


async def test_prepare_keeps_secret_values_in_the_redactor_only(repo: Path) -> None:
    prepared = await _prepare(repo, secret_report=_report(REPORT_ITEM, REPORT_ITEM))
    assert prepared.review.secret_detection_ran and len(prepared.review.secrets) == 2
    assert len(prepared.secret_findings) == 1  # the same secret twice is one finding
    assert prepared.redact("key AKIAQX4RZ7TW2YB3NM5K") == "key [REDACTED: AWS access token]"
    assert "AKIA" not in prepared.review.model_dump_json()


def _item(value: str, file: str, line: int, commit: str) -> dict[str, Any]:
    return {
        "name": "AWS access token",
        "raw_source_code_extract": value,
        "location": {"file": file, "start_line": line, "commit": {"sha": commit}},
    }


async def test_a_placeholder_secret_is_listed_not_raised(repo: Path) -> None:
    """User decision 2026-12-09: test data such as AWS's example key is no critical finding."""
    git_commits.branch_from(repo, "keys", "refs/heads/planted")
    sha = git_commits.commit(
        repo,
        "keys",
        {
            "app/keys.py": (
                'EXAMPLE_KEY = "AKIAIOSFODNN7EXAMPLE"\n'
                'REAL_KEY = "AKIAQX4RZ7TW2YB3NM5K"\n'
                'TOKEN = "AKIAQX4RZ7TW2YB3NM5K"  # a fake token, see the docs\n'
            )
        },
    )
    report = _report(
        _item("AKIAIOSFODNN7EXAMPLE", "app/keys.py", 1, sha),
        _item("AKIAQX4RZ7TW2YB3NM5K", "app/keys.py", 2, sha),
        _item("AKIAQX4RZ7TW2YB3NM5K", "app/keys.py", 3, sha),  # the same value, but its line says it is fake
    )
    prepared = await _prepare(repo, "keys", secret_report=report)
    reasons = [(s.line, s.placeholder) for s in prepared.review.secrets]
    assert reasons == [(1, "the value contains 'EXAMPLE'"), (2, None), (3, "its line says 'fake'")]
    assert [(f.line, f.severity) for f in prepared.secret_findings] == [(2, "critical")]  # only the real one
    raised = {f.id for f in prepared.secret_findings}
    assert set(prepared.placeholders) == {
        secret_finding(s).id for s in found_secrets(report) if s.line in (1, 3)
    } and not raised & set(prepared.placeholders)
    assert prepared.redact("AKIAIOSFODNN7EXAMPLE") != "AKIAIOSFODNN7EXAMPLE"  # placeholders are redacted too
    assert "AKIA" not in prepared.review.model_dump_json()


async def test_a_secret_line_falls_back_to_the_head_and_to_nothing(repo: Path) -> None:
    head = git_commits.sha_of(repo, "refs/heads/planted")
    report = _report(
        _item("AKIAQX4RZ7TW2YB3NM5K", "services/pipeline/db.py", 1, "0" * 40),  # a commit the repo lacks
        _item("AKIAQX4RZ7TW2YB3NM5K", "no/such/file.py", 1, head),
        _item("AKIAQX4RZ7TW2YB3NM5K", "services/pipeline/db.py", 10_000, head),  # past the end
    )
    prepared = await _prepare(repo, secret_report=report)
    assert [s.placeholder for s in prepared.review.secrets] == [None, None, None]
    assert len(prepared.secret_findings) == 3


# ── repository map ───────────────────────────────────────────────────────────


def test_the_repository_map() -> None:
    text = repository_map(
        ["a/b/c/d/e.py", "a/b/x.py", "pyproject.toml", "web/package.json", "README.md"], False
    )
    assert "a/ (2 files)" in text and "a/b/ (2 files)" in text and "a/b/c/ (1 files)" in text
    assert "a/b/c/d/" not in text  # depth 3
    assert text.endswith("Build manifests:\npyproject.toml\nweb/package.json")
    assert "(only top-level files)" in repository_map(["x.py"], False)
    assert repository_map([], True).endswith("(the repository is larger than the map shows)")
    huge = repository_map([f"d{n:05d}/f.py" for n in range(5000)], False)
    assert len(huge) <= 8_100 and huge.endswith("(map cut)")


async def test_prepare_draws_the_map_of_the_head(repo: Path) -> None:
    prepared = (await _prepare(repo)).review
    assert (
        "services/pipeline/ (" in prepared.repository_map
        and "ai-review-rules.yaml" in prepared.repository_map
    )
