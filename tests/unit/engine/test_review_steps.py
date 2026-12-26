"""Step 5 and the pipeline (plan R6): verify and recheck in one call or in groups, resume, digests,
tracked findings."""

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from ai_review.adapters.tools import read_only_tools
from ai_review.adapters.tools.submit_tools import SubmitTool
from ai_review.application.budget_guard import ReviewLimitReached
from ai_review.application.review_orchestrator import MemoryStepCache, digest, run_whole_review
from ai_review.application.steps.model import (
    ComponentData,
    FindingData,
    OpenFinding,
    PreparedReview,
    ScopeResult,
)
from ai_review.application.steps.prepare import SECRET_SOURCE, prepare
from ai_review.application.steps.verify import Item, groups, merge_duplicates, verify
from ai_review.domain.findings import Finding, FindingState, Severity, Side
from ai_review.domain.fingerprints import FindingId
from ai_review.domain.review_state import GateState, ReviewState, TrackedFinding
from ai_review.domain.scope import ToolScope
from ai_review.domain.secrets import FoundSecret, Redactor, SecretValue
from ai_review.ports.llm import TextPart
from ai_review.ports.tools import AnalyserReport
from tests.support import git_commits
from tests.support.fakes import FakeClock
from tests.support.scripted import ScriptedAdapter, result, submitting
from tests.unit.engine.conftest import MakeContext, sample_config, workspace

SQL_LINE = '    return conn.execute("SELECT * FROM users WHERE id = \'" + user_id + "\'")'


def candidate(**changes: Any) -> dict[str, Any]:
    return {
        "severity": "critical",
        "category": "security",
        "file": "services/pipeline/db.py",
        "line": 2,
        "title": "SQL built by concatenation",
        "explanation_md": "Injection.",
        "evidence": SQL_LINE,
    } | changes


def data(**changes: Any) -> FindingData:
    values = candidate(**changes)
    finding = Finding.create(
        severity=Severity(values["severity"]),
        category=values["category"],
        component=None,
        file=values["file"],
        line=values["line"],
        side=Side(values.get("side", "new")),
        title=values["title"],
        explanation_md=values["explanation_md"],
        evidence=values["evidence"],
        suggestion=None,
        rule_id=values.get("rule_id"),
    )
    return FindingData.of(finding, values.get("source", "review"))


async def _prepared(repo: Path, head: str = "planted", **options: Any) -> PreparedReview:
    values: dict[str, Any] = {
        "ignore": (),
        "full": False,
        "state": None,
        "threads": (),
        "secret_report": None,
    } | options
    return (await prepare(workspace=workspace(repo, head), **values)).review


def _scope(prepared: PreparedReview) -> ScopeResult:
    return ScopeResult(
        affected=(ComponentData(component="data-pipeline", reason="r", paths=("services/pipeline/**",)),),
        excluded=(),
        changed_files=tuple(prepared.changed_paths),
    )


def _with_scope(context: Any, prepared: PreparedReview) -> Any:
    context.tool_scope = ToolScope(_scope(prepared).scope(), 2)
    return context


# ── step 5: verify and recheck ───────────────────────────────────────────────


def test_duplicates_keep_the_highest_severity_and_first_source() -> None:
    low = data(severity="medium", source="review")
    high = data(severity="critical", source="secret detection")
    (merged,) = merge_duplicates([low, high])
    assert (merged.severity, merged.source) == ("critical", "review")


async def _verify(context: Any, prepared: PreparedReview, candidates: list[FindingData], **options: Any):  # type: ignore[no-untyped-def]
    values: dict[str, Any] = {"secret_findings": [], "tracked_ids": set()} | options
    return await verify(context, prepared, candidates, values["secret_findings"], values["tracked_ids"])


def verdicts(*items: tuple[str, str, str, str], rechecks: list[dict[str, Any]] | None = None) -> Any:
    return submitting(
        "submit_verdicts",
        verdicts=[{"id": i, "verdict": v, "severity": s, "reason": r} for i, v, s, r in items],
        rechecks=rechecks or [],
    )


async def test_verify_confirms_keeps_the_higher_severity_rejects_and_filters_in_one_call(
    make_context: MakeContext, repo: Path
) -> None:
    prepared = await _prepared(repo)
    real = data()
    lowered = data(
        file="services/pipeline/routes/exports.py",
        title="Query id",
        evidence="request.query_params['user_id']",
    )
    doubtful = data(
        file="services/pipeline/export.py", line=9, severity="low", title="Swallowed", evidence="pass"
    )
    raised = data(file="services/pipeline/export.py", line=5, severity="medium", title="Try", evidence="try:")
    outside = data(file="README.md", line=1, title="Readme", evidence="# sample-monorepo")
    old_side = data(line=2, side="old", title="Old line", evidence="(user_id,)")
    tracked = data(title="Known", evidence="known evidence")
    adapter = ScriptedAdapter(
        verdicts(
            ("C1", "confirmed", "critical", "Real."),
            ("C2", "confirmed", "medium", "Internal only."),
            ("C3", "rejected", "low", "Intended."),
            ("C4", "confirmed", "critical", "Worse than said."),  # raised (defect 2026-12-11)
            ("C5", "confirmed", "critical", "Real."),
        )
    )
    outcome = await _verify(
        _with_scope(make_context(adapter), prepared),
        prepared,
        [real, lowered, doubtful, raised, outside, old_side, tracked],
        tracked_ids={tracked.id},
    )
    # the higher of the two judgments counts: a doubt never takes a finding below the gate (2026-12-11)
    assert {f.title: f.severity for f in outcome.confirmed} == {
        "SQL built by concatenation": "critical",
        "Query id": "critical",
        "Try": "critical",
        "Old line": "critical",
    }
    assert {r.id: r.reason for r in outcome.rejected} == {
        outside.id: "outside the review range",
        tracked.id: "already reported in this MR",
        doubtful.id: "Intended.",
    }
    (request,) = adapter.requests  # all five in one call (D3)
    assert request.model == "v" and request.system.startswith("Review step: verify\n")
    text = request.messages[0].text
    assert "## New findings to check\n### C1\n" in text and "### C5\n" in text and "Readme" not in text
    assert "Code (head):\n    1 def find_user(conn, user_id):" in text  # the code around it is given
    assert "Code (base):" in text  # the old side's code is from the start of the range
    # each records the commit whose code it is about, for later rechecks (UAT 2026-12-13)
    commits = {f.title: f.commit for f in outcome.confirmed}
    assert commits["Old line"] == prepared.base_of(old_side.file)
    assert {commits[t] for t in ("SQL built by concatenation", "Query id", "Try")} == {prepared.head_sha}


async def test_the_verifier_judges_rule_findings_by_the_team_s_rules(
    make_context: MakeContext, repo: Path
) -> None:
    """A finding under a team rule (rule_id) is checked against that rule: without the rules the verifier
    rejects a rule breach that is not a bug, such as a missing test, as a matter of taste."""
    prepared = await _prepared(repo)
    finding = data(rule_id="TEST-1", severity="medium", title="Fix without a regression test")
    rules = "TEST-1 A bug fix without a test that fails without the fix."
    adapter = ScriptedAdapter(verdicts(("C1", "confirmed", "medium", "Breaks TEST-1.")))
    context = make_context(adapter, config=sample_config(instructions=rules))
    await _verify(_with_scope(context, prepared), prepared, [finding])
    (request,) = adapter.requests
    assert rules in request.system
    assert "Rule: TEST-1" in request.messages[0].text


async def test_without_team_rules_the_verifier_gets_none(make_context: MakeContext, repo: Path) -> None:
    prepared = await _prepared(repo)
    adapter = ScriptedAdapter(verdicts(("C1", "confirmed", "critical", "Real.")))
    context = make_context(adapter, config=sample_config(instructions=None))
    await _verify(_with_scope(context, prepared), prepared, [data()])
    (request,) = adapter.requests
    assert "The team's rules" not in request.system


async def test_many_findings_are_checked_in_groups(make_context: MakeContext, repo: Path) -> None:
    prepared = await _prepared(repo)
    many = [data(category=f"c{n}", title=f"Problem {n}") for n in range(11)]
    # labels are unique across the groups (C1-C11); each call answers for its own
    adapter = ScriptedAdapter(verdicts(*((f"C{n}", "confirmed", "critical", "Real.") for n in range(1, 12))))
    outcome = await _verify(_with_scope(make_context(adapter), prepared), prepared, many)
    assert len(adapter.requests) == 2  # 10 and 1 (review.verify.max_items_per_call)
    assert len(outcome.confirmed) == 11


def _item(label: str, file: str, size: int = 10) -> Item:
    return Item(label=label, file=file, text="x" * (4 * size))


def test_groups_keep_a_files_findings_together() -> None:
    items = [_item("C1", "a.py"), _item("C2", "b.py"), _item("C3", "a.py"), _item("C4", "c.py")]
    assert [[i.label for i in g] for g in groups(items, 10, 1_000)] == [
        ["C1", "C2", "C3", "C4"]
    ]  # all fit: one
    split = groups(items, 3, 1_000)
    assert [[i.label for i in g] for g in split] == [["C1", "C3", "C2"], ["C4"]]  # a.py's two together
    by_tokens = groups(items, 10, 25)
    assert [[i.label for i in g] for g in by_tokens] == [["C1", "C3"], ["C2", "C4"]]
    big = [_item(f"C{n}", "a.py") for n in range(1, 6)]
    assert [len(g) for g in groups(big, 2, 1_000)] == [2, 2, 1]  # one file larger than a group is split
    assert groups([], 10, 1_000) == []


async def test_a_finding_without_a_verdict_is_rejected(make_context: MakeContext, repo: Path) -> None:
    prepared = await _prepared(repo)
    two = [data(), data(category="other", title="Second")]
    adapter = ScriptedAdapter(verdicts(("C1", "confirmed", "critical", "Real.")))
    outcome = await _verify(_with_scope(make_context(adapter), prepared), prepared, two)
    assert [f.title for f in outcome.confirmed] == ["SQL built by concatenation"]
    assert [r.reason for r in outcome.rejected] == ["the verifier gave no valid verdict"]


async def test_a_verifier_without_an_answer_rejects(make_context: MakeContext, repo: Path) -> None:
    prepared = await _prepared(repo)
    adapter = ScriptedAdapter(result(TextPart("I am not sure"), stop="refused"))
    outcome = await _verify(_with_scope(make_context(adapter), prepared), prepared, [data()])
    assert outcome.confirmed == () and outcome.rejected[0].reason == "the verifier gave no valid verdict"
    assert outcome.usage.input_tokens == 100


async def test_a_group_over_the_review_limit_leaves_its_findings_unverified(
    make_context: MakeContext, repo: Path
) -> None:
    class Stop:
        def before_call(self) -> None:
            raise ReviewLimitReached("input_tokens", "confirming")

        def record(self, usage: Any) -> None:
            pass

    prepared = await _prepared(repo)
    finding = _open("services/pipeline/db.py", "not there any more")
    prepared = prepared.model_copy(update={"open_findings": (finding,)})
    context = _with_scope(make_context(ScriptedAdapter(verdicts()), budget=Stop()), prepared)
    outcome = await _verify(context, prepared, [data()])
    assert outcome.unverified == (data().id,) and outcome.unrechecked == (finding.id,)
    assert outcome.confirmed == () and outcome.rejected == ()


def _match(file: str, evidence: str) -> FindingData:
    """A Secret Detection match, as prepare makes it."""
    return data(file=file, line=2, category="secret", title="Secret in the code: AWS", evidence=evidence,
                severity="critical", source=SECRET_SOURCE)  # fmt: skip


async def test_the_verifier_judges_each_secret_detection_match_by_reasoning(
    make_context: MakeContext, repo: Path
) -> None:
    """User decision 2026-12-25: no word lists or patterns decide whether a match is a placeholder; the
    verifier judges each one from the code around it, its value hidden. A real one is confirmed as
    critical, one judged no real secret is not raised and counted; a match tracked and not open is not
    judged."""
    prepared = await _prepared(repo)
    real = _match("services/pipeline/db.py", "AWS in services/pipeline/db.py line 2")
    fake = _match("services/pipeline/routes/exports.py", "AWS in services/pipeline/routes/exports.py line 2")
    known = _match("services/pipeline/other.py", "known")
    adapter = ScriptedAdapter(
        verdicts(
            ("S1", "confirmed", "low", "a live key"), ("S2", "rejected", "low", "a test fixture's value")
        )
    )
    outcome = await _verify(
        _with_scope(make_context(adapter), prepared), prepared, [],
        secret_findings=[real, fake, known], tracked_ids={known.id},
    )  # fmt: skip
    assert [(f.id, f.severity) for f in outcome.confirmed] == [(real.id, "critical")]  # its own severity
    assert outcome.placeholders == 1
    assert [(r.id, r.reason) for r in outcome.rejected] == [
        (fake.id, "no real secret: a test fixture's value")
    ]
    (request,) = adapter.requests
    text = request.messages[0].text
    assert (
        "## Secret Detection's matches to judge\n### S1" in text and "### S2" in text and "known" not in text
    )
    assert "judge it from the code around it" in request.system


async def test_a_match_without_a_verdict_is_a_real_secret(make_context: MakeContext, repo: Path) -> None:
    """A doubt never hides a secret: no answer from the verifier confirms the match."""
    prepared = await _prepared(repo)
    real = _match("services/pipeline/db.py", "AWS in services/pipeline/db.py line 2")
    adapter = ScriptedAdapter(result(TextPart("..."), stop="refused"))
    outcome = await _verify(
        _with_scope(make_context(adapter), prepared), prepared, [], secret_findings=[real]
    )
    assert [f.id for f in outcome.confirmed] == [real.id] and outcome.placeholders == 0


async def test_a_match_on_a_very_long_line_sends_the_verifier_only_a_window_around_it(
    make_context: MakeContext, repo: Path
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: a match in a minified file sent its whole line to the
    verifier, too long for the model, and the review failed on every rerun. A long line is cut to a window
    around the hidden value, after the value is redacted, so no part of it is ever cut free of its
    redaction."""
    value = "AKIAQX4RZ7TW2YB3NM5K"
    git_commits.branch_from(repo, "minified", "refs/heads/planted")
    sha = git_commits.commit(
        repo, "minified", {"web/app.min.js": "a" * 300_000 + f'key="{value}"' + "b" * 300_000 + "\n"}
    )
    prepared = await _prepared(repo, "minified")
    match = _match("web/app.min.js", "AWS in web/app.min.js line 1").model_copy(
        update={"line": 1, "commit": sha}
    )
    adapter = ScriptedAdapter(verdicts(("S1", "confirmed", "low", "a live key")))
    redact = Redactor([FoundSecret("AWS", "web/app.min.js", 1, sha, SecretValue(value))])
    outcome = await _verify(
        _with_scope(make_context(adapter, redact=redact), prepared), prepared, [], secret_findings=[match]
    )
    assert [f.id for f in outcome.confirmed] == [match.id]
    text = adapter.requests[0].messages[0].text
    assert len(text) < 20_000 and "[REDACTED: AWS]" in text and value not in text


async def test_on_a_long_line_each_item_is_shown_the_code_it_is_about(
    make_context: MakeContext, repo: Path
) -> None:
    """The next review of the Tier 3 MR, 2026-12-26: the window of a long line was around its first hidden
    value, whatever the item. A second secret on the line and a finding's evidence far into it were never
    shown, so the verifier judged the wrong value or code it could not see. Each item's window is around
    its own secret, or around its evidence."""
    first, second = "AKIAQX4RZ7TW2YB3NM5K", "Zq8vLm3TfR2wXy9PkD4s"
    git_commits.branch_from(repo, "minified", "refs/heads/planted")
    line = f'a="{first}";' + "b" * 200_000 + f'c="{second}";' + "d" * 200_000 + "eval(input_text);" + "e" * 9
    sha = git_commits.commit(repo, "minified", {"web/app.min.js": line + "\n"})
    prepared = await _prepared(
        repo, "minified",
        secret_report=AnalyserReport(
            kind="secret_detection", format="gitlab-secret-detection",
            content={"vulnerabilities": [
                {"name": rule, "raw_source_code_extract": value,
                 "location": {"file": "web/app.min.js", "start_line": 1, "commit": {"sha": sha}}}
                for rule, value in (("AWS", first), ("Generic", second))
            ]},
        ),
    )  # fmt: skip
    matches = [
        _match("web/app.min.js", f"{rule} in web/app.min.js line 1").model_copy(
            update={"line": 1, "commit": sha, "title": f"Secret in the code: {rule}"}
        )
        for rule in ("AWS", "Generic")
    ]
    found = data(file="web/app.min.js", line=1, title="eval of input", evidence="eval(input_text);")
    pairs = (("AWS", first), ("Generic", second))
    redact = Redactor([FoundSecret(r, "web/app.min.js", 1, sha, SecretValue(v)) for r, v in pairs])
    adapter = ScriptedAdapter(verdicts(("C1", "confirmed", "high", "r"), ("S1", "confirmed", "low", "r"),
                                       ("S2", "confirmed", "low", "r")))  # fmt: skip
    context = _with_scope(make_context(adapter, redact=redact), prepared)
    await _verify(context, prepared, [found], secret_findings=matches)
    text = adapter.requests[0].messages[0].text
    c1, s1, s2 = (text.split(f"### {label}")[1].split("### ")[0] for label in ("C1", "S1", "S2"))
    assert c1.split("Code (")[1].count("eval(input_text);") == 1, c1[-600:]
    code_1, code_2 = s1.split("Code (")[1], s2.split("Code (")[1]
    assert "[REDACTED: AWS]" in code_1 and "[REDACTED: Generic]" not in code_1
    assert "[REDACTED: Generic]" in code_2 and "[REDACTED: AWS]" not in code_2
    assert len(text) < 30_000 and first not in text and second not in text


@pytest.mark.parametrize("reported", ["whole", "header"])
async def test_a_key_of_several_lines_never_reaches_the_verifier(
    make_context: MakeContext, repo: Path, reported: str
) -> None:
    """F-a3b59c34: the verifier redacted the code line by line, so a key Secret Detection reported whole
    was never replaced, and of one reported by its BEGIN line only that line was. Neither part of the
    key is in the request now, and the code keeps its line numbers."""
    header, footer = "-----BEGIN " + "SAMPLE DATA-----", "-----END " + "SAMPLE DATA-----"
    body = ["TWFkZVVwRmlyc3RMaW5lT2ZUaGVCbG9jaw", "TWFkZVVwU2Vjb25kTGluZU9mVGhlQmxvY2s="]
    block = "\n".join([header, *body, footer])
    git_commits.branch_from(repo, "armored", "refs/heads/planted")
    sha = git_commits.commit(repo, "armored", {"app/keys.py": f'x = 1\nKEY = """\n{block}\n"""\ny = 2\n'})
    value = block if reported == "whole" else header
    report = AnalyserReport(
        kind="secret_detection", format="gitlab-secret-detection",
        content={"vulnerabilities": [{
            "name": "private key", "raw_source_code_extract": value,
            "location": {"file": "app/keys.py", "start_line": 3, "commit": {"sha": sha}},
        }]},
    )  # fmt: skip
    ready = await prepare(
        workspace=workspace(repo, "armored"), ignore=(), full=False, state=None, threads=(),
        secret_report=report,
    )  # fmt: skip
    adapter = ScriptedAdapter(verdicts(("S1", "confirmed", "low", "a live key")))
    context = _with_scope(make_context(adapter, redact=ready.redact), ready.review)
    outcome = await _verify(context, ready.review, [], secret_findings=list(ready.secret_findings))
    assert len(outcome.confirmed) == 1
    text = adapter.requests[0].messages[0].text
    assert not any(line in text for line in block.splitlines()), text
    assert "[REDACTED: private key]" in text and "y = 2" in text


async def test_binary_findings_skip_the_verifier(make_context: MakeContext, repo: Path) -> None:
    prepared = await _prepared(repo)
    binary = data(
        file="assets/logo.png", line=None, category="binary", title="Binary", evidence="binary file"
    )
    adapter = ScriptedAdapter(verdicts())
    outcome = await _verify(
        _with_scope(make_context(adapter), prepared), prepared, [], secret_findings=[binary]
    )
    assert [f.id for f in outcome.confirmed] == [binary.id] and adapter.requests == []


def _open(file: str, evidence: str, line: int | None = 2) -> OpenFinding:
    return OpenFinding(
        id="F-0000000a", severity="high", file=file, line=line, title="t", key="k", evidence=evidence,
        has_thread=True,
    )  # fmt: skip


async def test_rechecking_open_findings(make_context: MakeContext, repo: Path) -> None:
    prepared = await _prepared(repo)
    present = _open(
        "services/pipeline/routes/exports.py", "user_id   =   request.query_params['user_id']", line=7
    )
    gone_file = _open("services/pipeline/removed.py", "x").model_copy(update={"id": "F-0000000b"})
    changed = _open("services/pipeline/db.py", "old code that is not there").model_copy(
        update={"id": "F-0000000c"}
    )
    adapter = ScriptedAdapter(
        verdicts(rechecks=[{"id": "O1", "status": "fixed", "reason": "Parameterised now."}])
    )
    prepared = prepared.model_copy(update={"open_findings": (present, gone_file, changed)})
    outcome = await _verify(_with_scope(make_context(adapter), prepared), prepared, [])
    assert {r.id: (r.status, r.line, r.reason) for r in outcome.rechecked} == {
        present.id: ("still_present", 2, "the code is unchanged"),  # found by evidence, whitespace ignored
        gone_file.id: ("obsolete", None, "the file was removed"),
        changed.id: ("fixed", None, "Parameterised now."),
    }
    assert [r.id for r in outcome.rechecked] == [present.id, gone_file.id, changed.id]  # the MR's order
    (request,) = adapter.requests
    assert request.model == "v" and "## Earlier findings to recheck\n### O1\n" in request.messages[0].text


async def test_a_recheck_shows_the_finding_as_posted_and_the_replies(
    make_context: MakeContext, repo: Path
) -> None:
    """UAT 2026-12-12: the model rechecked 11 Secret Detection findings from their title and a one-line
    evidence, was told their code had changed, and called them obsolete at the commit they were raised on. It
    now reads the finding as posted and what people replied, and no premise is stated."""
    prepared = await _prepared(repo)
    secret = _open(
        "services/pipeline/db.py", "AWS Access Key ID in services/pipeline/db.py line 2, commit abc"
    ).model_copy(
        update={
            "note": "GitLab Secret Detection found a secret. It is in the Git history even if a later commit "
            "removes it.",
            "replies": ("@dev: This is a fake generated test key.",),
        }
    )
    prepared = prepared.model_copy(update={"open_findings": (secret,)})
    adapter = ScriptedAdapter(verdicts(rechecks=[{"id": "O1", "status": "still_present", "reason": "r"}]))
    await _verify(_with_scope(make_context(adapter), prepared), prepared, [])
    (request,) = adapter.requests
    sent = request.messages[0].text
    assert "It is in the Git history even if a later commit removes it." in sent
    assert "@dev: This is a fake generated test key." in sent
    assert "whose code changed" not in request.system and "[REDACTED: <rule>]" in request.system


FIXTURE = "ITEM = {\n    'extract': load_fixture('key'),\n}\n"


async def test_a_recheck_reads_the_code_the_finding_was_raised_on_and_where_it_is_now(
    make_context: MakeContext, repo: Path
) -> None:
    """UAT 2026-12-13: Secret Detection raised a secret on line 142 of the commit that added it; at the head
    the line had moved to 208. The recheck showed the model only the head's line 142, which held no key, the
    model called the finding fixed, and the next review raised it again ("Reappeared")."""
    found = git_commits.commit(repo, "planted", {"tests/fixture.py": FIXTURE})
    moved = "".join(f"# note {n}\n" for n in range(200)) + FIXTURE  # the line is 202 now
    git_commits.commit(repo, "planted", {"tests/fixture.py": moved})
    prepared = await _prepared(repo)
    finding = _open("tests/fixture.py", f"Rule in tests/fixture.py line 2, commit {found[:12]}").model_copy(
        update={"found_sha": found}
    )
    prepared = prepared.model_copy(update={"open_findings": (finding,)})
    adapter = ScriptedAdapter(verdicts(rechecks=[{"id": "O1", "status": "still_present", "reason": "r"}]))
    await _verify(_with_scope(make_context(adapter), prepared), prepared, [])
    (request,) = adapter.requests
    sent = request.messages[0].text
    assert f"Code (commit {found[:12]}, where it was found):\n" in sent
    assert "    2     'extract': load_fixture('key')," in sent
    assert "Code (head, now):\n" in sent and "  202     'extract': load_fixture('key')," in sent


async def test_a_recheck_on_the_commit_it_was_raised_on_shows_the_code_once(
    make_context: MakeContext, repo: Path
) -> None:
    prepared = await _prepared(repo)
    finding = _open("services/pipeline/db.py", "old code that is not there").model_copy(
        update={"found_sha": prepared.head_sha}
    )
    prepared = prepared.model_copy(update={"open_findings": (finding,)})
    adapter = ScriptedAdapter(verdicts(rechecks=[{"id": "O1", "status": "still_present", "reason": "r"}]))
    await _verify(_with_scope(make_context(adapter), prepared), prepared, [])
    sent = adapter.requests[0].messages[0].text
    assert sent.count("\nCode ") == 1 and "Code (head):\n" in sent


@pytest.mark.parametrize(("verdict", "status"), [("rejected", "placeholder"), ("confirmed", "still_present")])
async def test_an_open_secret_is_rechecked_by_the_verifiers_judgment_of_its_match(
    make_context: MakeContext, repo: Path, verdict: str, status: str
) -> None:
    """An open secret finding whose match Secret Detection still reports is judged with it (S1): judged no
    real secret, it is resolved as ``placeholder`` with the verifier's reason; otherwise it stays open."""
    prepared = await _prepared(repo)
    match = _match("services/pipeline/db.py", "AWS in services/pipeline/db.py line 2")
    earlier = _open("services/pipeline/db.py", match.evidence).model_copy(update={"id": match.id})
    prepared = prepared.model_copy(update={"open_findings": (earlier,)})
    adapter = ScriptedAdapter(verdicts(("S1", verdict, "low", "the reason")))
    outcome = await _verify(
        _with_scope(make_context(adapter), prepared), prepared, [],
        secret_findings=[match], tracked_ids={match.id},
    )  # fmt: skip
    assert [(r.id, r.status, r.reason) for r in outcome.rechecked] == [(match.id, status, "the reason")]
    assert outcome.confirmed == () and "### O1" not in adapter.requests[0].messages[0].text


async def test_a_failed_recheck_keeps_the_finding_open(make_context: MakeContext, repo: Path) -> None:
    prepared = await _prepared(repo)
    finding = _open("services/pipeline/db.py", "not there any more")
    prepared = prepared.model_copy(update={"open_findings": (finding,)})
    adapter = ScriptedAdapter(result(TextPart("..."), stop="refused"))
    outcome = await _verify(_with_scope(make_context(adapter), prepared), prepared, [])
    assert [(r.status, r.reason) for r in outcome.rechecked] == [
        ("still_present", "could not be rechecked; kept open")
    ]


# ── the pipeline ─────────────────────────────────────────────────────────────


def _routes(**overrides: Any) -> dict[str, list[Any]]:
    routes: dict[str, list[Any]] = {
        "triage": [
            submitting(
                "submit_triage",
                affected=[],
                excluded=[],
                focus=[],
                context=[],
                trivial=[],
                summary="Adds a query.",
            )
        ],
        "review": [submitting("submit_review", findings=[candidate()])],
        "verify": [verdicts(("C1", "confirmed", "critical", "Real."))],
    }
    return routes | overrides


async def _run(repo: Path, adapter: ScriptedAdapter, head: str = "planted", **options: Any):  # type: ignore[no-untyped-def]
    return await run_whole_review(
        config=options.pop("config", sample_config()),
        adapter=adapter,
        workspace=workspace(repo, head),
        clock=FakeClock(),
        tool_factory=read_only_tools,
        submission_factory=SubmitTool,
        **options,
    )


async def test_a_rerun_without_new_commits_reviews_the_range_again_and_rechecks(repo: Path) -> None:
    """User decision 2026-12-13: a rerun on the same commit reviews the last range again (before: it only
    rechecked, with no triage and no review)."""
    head = git_commits.sha_of(repo, "refs/heads/planted")
    evidence = 'conn.execute("SELECT'
    finding = TrackedFinding(
        severity=Severity.CRITICAL, state=FindingState.OPEN, file="services/pipeline/db.py", line=2,
        title="SQL", key="security", evidence=evidence, has_thread=False, state_changed_sha=None,
    )  # fmt: skip
    from ai_review.domain.fingerprints import fingerprint

    state = ReviewState(
        gate=GateState.BLOCKED, gate_sha=head, last_reviewed_sha=head,
        findings={fingerprint(finding.file, finding.key, evidence): finding},
    )  # fmt: skip
    adapter = ScriptedAdapter(routes=_routes())
    outcome = await _run(repo, adapter, state=state)
    assert outcome.prepared.kind == "repeat" and outcome.triage is not None
    assert [r.status for r in outcome.verify.rechecked] == ["still_present"]  # its code is unchanged
    assert adapter.requests != []


async def test_a_changed_setting_invalidates_saved_steps(repo: Path) -> None:
    cache = MemoryStepCache()
    adapter = ScriptedAdapter(routes=_routes())
    await _run(repo, adapter, cache=cache)
    before = len(adapter.requests)
    await _run(repo, adapter, cache=cache, config=sample_config(focus=("performance",)))
    assert len(adapter.requests) == 2 * before  # every step ran again


async def test_a_step_saved_by_an_older_version_runs_again(repo: Path) -> None:
    # a review saved before "what_changed" left the review's output (2026-12-09) must not fail a retry
    cache = MemoryStepCache()
    adapter = ScriptedAdapter(routes=_routes())
    await _run(repo, adapter, cache=cache)
    before = len(adapter.requests)
    for key, (saved_digest, output) in list(cache.rows.items()):
        cache.rows[key] = (saved_digest, {**output, "what_changed": "an older field"})
    await _run(repo, adapter, cache=cache)
    assert len(adapter.requests) == 2 * before  # each step ran again instead of failing the review


def test_the_review_asks_for_a_brief_and_takes_a_submission_without_one() -> None:
    from ai_review.adapters.tools.submit_tools import SubmitTool
    from ai_review.application.steps.model import CandidateSubmission, ReviewSubmission

    schema = SubmitTool("submit_review", "d", ReviewSubmission).spec.input_schema
    item = schema["properties"]["findings"]["items"]
    assert "brief" in item["required"] and "brief" in item["properties"]  # models are told to write one
    assert "what_changed" not in schema["properties"]
    parsed = CandidateSubmission.model_validate(candidate())  # one that leaves it out is still taken
    assert parsed.brief == ""
    briefed = FindingData.from_submission(
        CandidateSubmission.model_validate(candidate(brief=" Two\n sentences.  Here. ")), "review"
    )
    assert briefed.brief == "Two sentences. Here."


def test_digests_are_stable_and_sensitive() -> None:
    a = digest("x", {"b": 1, "a": [1, 2]}, frozenset({"z", "y"}), data())
    assert a == digest("x", {"a": [1, 2], "b": 1}, frozenset({"y", "z"}), data())
    assert a != digest("x", {"a": [1, 2], "b": 2}, frozenset({"y", "z"}), data())
    assert len(a) == 64


async def test_tracked_ids_reach_the_verifier(repo: Path) -> None:
    adapter = ScriptedAdapter(routes=_routes())
    known = data()
    finding = TrackedFinding(
        severity=Severity.CRITICAL, state=FindingState.ACCEPTED, file=known.file, line=2, title="SQL",
        key="security", evidence=known.evidence, has_thread=True, state_changed_sha=None,
    )  # fmt: skip
    last = git_commits.sha_of(repo, "refs/heads/main")
    state = ReviewState(
        gate=GateState.CLEAR, gate_sha=last, last_reviewed_sha=last, findings={FindingId(known.id): finding}
    )
    outcome = await _run(repo, adapter, state=state, config=dataclasses.replace(sample_config(), full=True))
    assert outcome.verify.confirmed == ()  # a person accepted it: never raised again
    assert [r.reason for r in outcome.verify.rejected] == ["already reported in this MR"]


async def test_a_fixed_finding_that_comes_back_is_confirmed_again(repo: Path) -> None:
    # design §3.6: a fixed (or obsolete) finding that reappears is reported again, so its thread can be
    # reopened; only open and accepted findings count as "already reported".
    adapter = ScriptedAdapter(routes=_routes())
    known = data()
    fixed = TrackedFinding(
        severity=Severity.CRITICAL, state=FindingState.FIXED, file=known.file, line=2, title="SQL",
        key="security", evidence=known.evidence, has_thread=True, state_changed_sha="abc1234",
    )  # fmt: skip
    last = git_commits.sha_of(repo, "refs/heads/main")
    state = ReviewState(
        gate=GateState.CLEAR, gate_sha=last, last_reviewed_sha=last, findings={FindingId(known.id): fixed}
    )
    outcome = await _run(repo, adapter, state=state, config=dataclasses.replace(sample_config(), full=True))
    assert [f.id for f in outcome.verify.confirmed] == [known.id]


async def test_a_re_review_sends_the_new_commits_and_the_open_findings_code(repo: Path) -> None:
    """User decision 2026-12-09: after new commits, the review reads them and the open findings' changes, not
    the whole MR again."""
    from ai_review.domain.fingerprints import fingerprint

    last = git_commits.sha_of(repo, "refs/heads/planted")
    git_commits.commit(repo, "planted", {"services/pipeline/later.py": "x = 1\n"})
    evidence = 'conn.execute("SELECT'
    finding = TrackedFinding(
        severity=Severity.CRITICAL, state=FindingState.OPEN, file="services/pipeline/db.py", line=2,
        title="SQL", key="security", evidence=evidence, has_thread=False, state_changed_sha=None,
    )  # fmt: skip
    state = ReviewState(
        gate=GateState.BLOCKED, gate_sha=last, last_reviewed_sha=last,
        findings={fingerprint(finding.file, finding.key, evidence): finding},
    )  # fmt: skip
    adapter = ScriptedAdapter(routes=_routes())
    outcome = await _run(repo, adapter, state=state)
    assert outcome.prepared.kind == "re_review"
    assert [f.path for f in outcome.prepared.changed_files] == ["services/pipeline/later.py"]
    (review,) = adapter.step_requests("review")
    sent = review.messages[0].text
    assert sent.startswith("## Re-review\nThis is a re-review.")
    assert "### open finding " in sent and "[critical] SQL — services/pipeline/db.py:2" in sent
    assert "services/pipeline/later.py" in sent.split("## Every change since the last review")[1]
    assert "routes/exports.py" not in sent  # the MR's earlier, already reviewed change is not sent


def test_a_short_line_is_shown_whole_and_a_long_one_as_a_window() -> None:
    from ai_review.application.steps.verify import LINE_CHARS, short_line

    assert short_line("x = 1") == "x = 1"
    plain = "a" * (LINE_CHARS * 3)
    assert short_line(plain) == "a" * LINE_CHARS + "…"  # no hidden value: its start
    at_end = "b" * (LINE_CHARS * 3) + "[REDACTED: AWS]"
    shown = short_line(at_end)
    assert shown.startswith("…") and shown.endswith("[REDACTED: AWS]") and len(shown) <= LINE_CHARS + 2
    marked = "c" * 5_000 + "first()" + "c" * 5_000 + "second()" + "c" * 5_000
    windows = short_line(marked, ["second()", "first()", ""])
    assert windows.count("…") == 3 and "first()" in windows and "second()" in windows  # one window each
    assert short_line(marked, ["absent()"]) == "c" * LINE_CHARS + "…"  # no mark found: as without marks
    near = "c" * 5_000 + "x()" + "c" * 10 + "y()" + "c" * 5_000
    assert short_line(near, ["x()", "y()"]).count("…") == 2  # windows that overlap become one
